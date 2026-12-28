"""Verify the existing CRM registration from an authorized Accio Desktop terminal."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from time import perf_counter
from uuid import uuid4

from .acceptance import BLOCKED, FACTORY, PERIOD, PRIVATE, Q3, STATUS, sql_service_status


def payload(stdout):
    for line in stdout.splitlines():
        try:
            envelope = json.loads(line)
        except ValueError:
            continue
        if not isinstance(envelope, dict):
            continue
        value = envelope.get('result', envelope)
        if not isinstance(value, dict):
            continue
        if isinstance(value.get('structuredContent'), dict):
            return value['structuredContent']
        for content in value.get('content', []):
            try:
                result = json.loads(content.get('text', ''))
            except ValueError:
                continue
            if isinstance(result, dict) and 'query_status' in result:
                return result
        if 'query_status' in value:
            return value
    return {}


def call(cli, node, server, name, params, directory):
    arguments = directory / (uuid4().hex + '.json')
    with arguments.open('x', encoding='utf-8') as file:
        json.dump(params, file)
    start = perf_counter()
    try:
        result = subprocess.run([node, str(cli), 'call', '--server', server, name,
                                 '--raw', '--json-file', str(arguments)], timeout=45,
                                capture_output=True, text=True, encoding='utf-8', errors='replace')
        response = payload(result.stdout)
        record = {'elapsed_ms': round((perf_counter() - start) * 1000, 3), 'exit_code': result.returncode,
                  'snapshot_id': response.get('snapshot_id'), 'query_id': response.get('query_id'),
                  'errors': [item['code'] for item in response.get('errors', [])]}
        if not response:
            diagnostic = result.stderr + result.stdout
            if 'ECONNREFUSED' in diagnostic:
                record['transport_error'] = 'GATEWAY_UNAVAILABLE'
            elif '401' in diagnostic or 'Unauthorized' in diagnostic:
                record['transport_error'] = 'ACCIO_SESSION_REQUIRED'
            else:
                record['transport_error'] = 'NO_MCP_RESULT'
        return record, response
    except subprocess.TimeoutExpired:
        return {'transport_error': 'ACCIO_CALL_TIMEOUT'}, {}
    finally:
        arguments.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cli', type=Path, required=True, help='Path to the installed accio-mcp.mjs')
    parser.add_argument('--node', default='node')
    parser.add_argument('--server', default='crm-ai-bridge-real')
    parser.add_argument('--sql-service', default='MSSQL$SQLEXPRESS')
    parser.add_argument('--require-sql-stopped', action='store_true')
    args = parser.parse_args()
    cli = args.cli.resolve(strict=True)
    directory = PRIVATE / 'sqlite-acceptance' / uuid4().hex
    directory.mkdir(parents=True)
    evidence = directory / 'accio.json'
    report = {'created_at': datetime.now(timezone.utc).isoformat(), 'result': 'FAIL', 'calls': {},
              'require_sql_stopped': args.require_sql_stopped}

    def invoke(name, params, expected=None):
        entry, value = call(cli, args.node, args.server, name, params, directory)
        good = bool(value and value.get('query_id') and value.get('snapshot_id') and value.get('task_id'))
        if expected is not None:
            good = good and value.get('query_status') != 'SUCCESS' and expected in entry['errors']
        else:
            good = good and value.get('query_status') == 'SUCCESS' and not entry['errors']
        report['calls'][name] = dict(entry, result='PASS' if good else 'FAIL')
        if not good:
            raise ValueError('Accio MCP did not return the expected receipt')
        return value

    try:
        if args.require_sql_stopped:
            report['sql_before'] = sql_service_status(args.sql_service)
            if report['sql_before'] != {'state': 1, 'pid': 0}:
                raise ValueError('The SQL service is running')
        state = invoke(STATUS, {})
        source = state['data']
        if (source.get('reader_name') != 'sqlite_readonly' or source.get('access_mode') != 'READ_ONLY'
                or source.get('is_sysadmin') is not False):
            raise ValueError('Accio registration did not launch the SQLite reader')
        pin = {'task_id': state['task_id']}
        top = invoke(Q3, {**PERIOD, **pin, 'limit': 10})
        ranked = top['data']['rankings']
        report['rank_counts'] = {currency: len(rows) for currency, rows in ranked.items()}
        if report['rank_counts'] != {'USD': 10, 'EUR': 1, 'CNY': 6}:
            raise ValueError('Quarterly rank counts do not match the audited scope')
        cid = ranked['USD'][0]['customer_id']
        factory = invoke(FACTORY, {**PERIOD, **pin, 'customer_id': cid})
        blocked = invoke(BLOCKED, {**pin, 'customer_id': cid}, 'RELATIONSHIP_UNVERIFIED')
        if any(value['snapshot_id'] != state['snapshot_id'] or value['task_id'] != state['task_id']
               for value in (top, factory, blocked)):
            raise ValueError('The Accio session mixed tasks or snapshots')
        if not 1 <= len(factory['data']['factories']) <= 3:
            raise ValueError('Accio factory query did not return ranked rows')
        if args.require_sql_stopped:
            report['sql_after'] = sql_service_status(args.sql_service)
            if report['sql_after'] != report['sql_before']:
                raise ValueError('The SQL service changed during acceptance')
        report['result'] = 'PASS_REAL_ACCIO_SQLITE'
    except (OSError, ValueError, KeyError, TypeError) as error:
        report['error_category'] = type(error).__name__
    finally:
        with evidence.open('x', encoding='utf-8') as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps({'result': report['result'], 'calls': report['calls'], 'report': str(evidence)},
                     ensure_ascii=False))
    return 0 if report['result'] == 'PASS_REAL_ACCIO_SQLITE' else 1


if __name__ == '__main__':
    raise SystemExit(main())
