"""Exercise the two real MCP backends. Evidence contains counts, never business values."""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pywintypes import error as WindowsError
from pywintypes import com_error as WindowsComError

from .analytics import HISTORY_FIELDS


ROOT = next(p for p in Path(__file__).resolve().parents if (p / "AGENTS.md").is_file())
PRIVATE = ROOT / 'private'
PERIOD = {'year': 2026, 'quarter': 3}
BLOCKED = 'get_customer_products'
Q3 = 'get_quarterly_top_customers'
STATUS = 'get_database_status'
FACTORY = 'get_customer_factory_distribution'
ORDERS = 'get_customer_category_orders'
FACTORY_SUMMARY = 'get_category_factory_summary'
DECIMAL_FIELDS = {
    'quantity', 'original_sales_quantity', 'original_sales_standard_quantity', 'released_standard_quantity',
    'sales_unit_price_original', 'original_sales_line_amount', 'sales_amount',
    'purchase_unit_price_rmb', 'purchase_amount_rmb',
}
RECEIPT = {
    'request_id', 'query_id', 'query_time', 'query_status', 'task_id', 'snapshot_id',
    'business_rule_version', 'mapping_version', 'database_version', 'data_cutoff',
    'date_range', 'filters', 'currency', 'units', 'source_tables', 'source_fields',
    'source_record_count', 'matched_count', 'unmatched_count', 'duplicate_count',
    'validation_status', 'warnings', 'errors', 'evidence_refs', 'data',
}


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def case_inputs(historical):
    """Reuse identifiers from the existing reviewed real SQL Server run."""
    receipts = {row['tool']: row for row in historical['receipts']}
    ranks = historical['rankings']['rankings']
    top_customer = ranks['USD'][0]
    customer_id = top_customer['customer_id']
    quote = receipts['get_customer_quotes']['data'][0]
    initial_quotes = next(row['data'] for row in historical['receipts'] if row['tool'] == 'get_customer_quotes')
    quote_customer_id = customer_id if initial_quotes else receipts['find_customer']['data'][1]['customer_id']
    contract = receipts['get_customer_contracts']['data'][0]
    purchase = historical['details'][str(customer_id)]['rows'][0]
    return {
        STATUS: {},
        'list_business_tables': {'limit': 50},
        'find_customer': {'name': top_customer['customer_name'], 'limit': 50},
        'find_product': {'name': '示例品类', 'limit': 5},
        'get_customer_quotes': {'customer_id': quote_customer_id, 'limit': 50},
        'get_quote_details': {'quote_id': quote['quote_id'], 'limit': 5},
        'get_customer_contracts': {'customer_id': customer_id, 'limit': 50},
        'get_contract_details': {'contract_id': contract['contract_id'], 'limit': 5},
        'get_customer_overview': {'customer_id': customer_id},
        'get_customer_profile': {'customer_id': customer_id},
        'get_customer_business_profile': {'customer_id': customer_id},
        'get_customer_contracts_in_year': {'customer_id': customer_id, 'year': 2026, 'limit': 50},
        'get_customer_contract_items': {'customer_id': customer_id, 'year': 2026, 'limit': 50},
        'find_product_specifications': {'specification': '1', 'limit': 5},
        'get_purchase_orders': {'counterparty_id': purchase['factory_id'], 'year': 2026, 'limit': 50},
        'get_purchase_order_details': {'purchase_id': purchase['purchase_id'], 'limit': 50},
        Q3: {**PERIOD, 'limit': 10},
        FACTORY: {'customer_id': customer_id, **PERIOD},
        ORDERS: {'customer_id': customer_id, **PERIOD, 'limit': 5},
        FACTORY_SUMMARY: PERIOD,
        BLOCKED: {'customer_id': customer_id},
    }


def clean(value, *, status=False):
    """Ignore process-local aliases and the physical backend's identity fields only."""
    if isinstance(value, list):
        return [clean(row) for row in value]
    if isinstance(value, dict):
        backend_fields = {'engine_version', 'reader_name'} if status else set()
        return {key: clean(item) for key, item in value.items()
                if not key.endswith('_alias') and key not in backend_fields}
    return value


def compare(left, right, path=()):
    """Return the location of the first mismatch, without recording either value."""
    if type(left) is not type(right):
        return path + ('type',)
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return path + ('keys',)
        for key in left:
            issue = compare(left[key], right[key], path + (key,))
            if issue is not None:
                return issue
    elif isinstance(left, list):
        if len(left) != len(right):
            return path + ('length',)
        for i, (a, b) in enumerate(zip(left, right)):
            issue = compare(a, b, path + (str(i),))
            if issue is not None:
                return issue
    elif left != right:
        return path + ('value',)
    return None


def counters(pid):
    # Open query handles only. A restricted account may not see the SQL process.
    import win32api
    import win32process
    handle = win32api.OpenProcess(0x1000, False, pid)
    try:
        memory = win32process.GetProcessMemoryInfo(handle)
        times = win32process.GetProcessTimes(handle)
        return {
            'working_set_bytes': memory['WorkingSetSize'],
            'lifetime_peak_working_set_bytes': memory['PeakWorkingSetSize'],
            'cpu_seconds': (times['KernelTime'] + times['UserTime']) / 10_000_000,
        }
    finally:
        handle.Close()


def performance_counters(pid):
    """Use read-only WMI counters for the separately owned SQL/reader processes."""
    from win32com.client import GetObject
    namespace = GetObject(r'winmgmts:\\.\root\cimv2')
    fields = 'WorkingSet, WorkingSetPeak, PercentProcessorTime'
    rows = namespace.ExecQuery(f'SELECT {fields} FROM Win32_PerfRawData_PerfProc_Process WHERE IDProcess = {pid}')
    for row in rows:
        return {
            'working_set_bytes': int(row.WorkingSet),
            'lifetime_peak_working_set_bytes': int(row.WorkingSetPeak),
            'cpu_seconds': int(row.PercentProcessorTime) / 10_000_000,
        }
    raise OSError('Windows process counter not available')


def descendant_pids():
    # The SDK owns the subprocess. Enumerate parent IDs without reading command lines.
    import ctypes as c
    from ctypes import wintypes as w

    class ProcessEntry(c.Structure):
        _fields_ = [('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('pid', w.DWORD),
                    ('heap', c.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                    ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                    ('exe', w.WCHAR * 260)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(ProcessEntry)]
    kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(ProcessEntry)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == c.c_void_p(-1).value:
        raise OSError(c.get_last_error(), 'Cannot enumerate test process descendants')
    entry = ProcessEntry()
    entry.dwSize = c.sizeof(entry)
    entries = {}
    try:
        active = kernel.Process32FirstW(snapshot, c.byref(entry))
        while active:
            entries[entry.pid] = (entry.parent, entry.exe)
            active = kernel.Process32NextW(snapshot, c.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    queue = [os.getpid()]
    descendants = {}
    while queue:
        parent = queue.pop()
        for pid, (ppid, name) in entries.items():
            if ppid == parent and pid not in descendants:
                descendants[pid] = name
                queue.append(pid)
    return descendants


def sql_service_status(name):
    import win32service as service
    scm = service.OpenSCManager(None, None, service.SC_MANAGER_CONNECT)
    try:
        target = service.OpenService(scm, name, service.SERVICE_QUERY_STATUS)
        try:
            result = service.QueryServiceStatusEx(target)
            return {'state': result['CurrentState'], 'pid': result['ProcessId']}
        finally:
            service.CloseServiceHandle(target)
    finally:
        service.CloseServiceHandle(scm)


def observe(sql_service):
    try:
        pids = descendant_pids()
        if sql_service:
            pid = sql_service_status(sql_service)['pid']
            if pid:
                pids[pid] = 'SQL Server engine'
    except (OSError, WindowsError) as exc:
        return {'unavailable': type(exc).__name__}
    processes = {}
    for pid, name in pids.items():
        try:
            processes[pid] = {'name': name, **counters(pid)}
        except (OSError, WindowsError):
            try:
                processes[pid] = {'name': name, **performance_counters(pid)}
            except (OSError, WindowsError, WindowsComError) as exc:
                processes[pid] = {'name': name, 'unavailable': type(exc).__name__}
    return {'processes': processes}


def offline_observation(sql_service):
    """Inspect loaded libraries of this client's new Python descendants."""
    import win32api
    import win32process
    processes = descendant_pids()
    observation = {'service': sql_service_status(sql_service), 'tree': processes, 'python': []}
    for pid, name in processes.items():
        if not name.casefold().startswith('python'):
            continue
        try:
            handle = win32api.OpenProcess(0x410, False, pid)  # Query and VM read only.
            try:
                modules = [Path(win32process.GetModuleFileNameEx(handle, item)).name.casefold()
                           for item in win32process.EnumProcessModules(handle)]
            finally:
                handle.Close()
            observation['python'].append({'pid': pid, 'modules_checked': len(modules),
                'odbc_modules': sorted(item for item in modules
                                       if 'odbc' in item or item.startswith(('sqlsrv', 'sqlncli')))})
        except (OSError, WindowsError) as exc:
            observation['python'].append({'pid': pid, 'unavailable': type(exc).__name__})
    return observation


def offline_ok(observations):
    """SCM state 1 is SERVICE_STOPPED. A complete Python sample proves library absence."""
    service_off = all(item['service'] == {'state': 1, 'pid': 0} for item in observations)
    python = [process for item in observations for process in item['python']]
    no_sql_tree = not any('sqlservr.exe' == name.casefold()
                          for item in observations for name in item['tree'].values())
    checked = [item for item in python if item.get('modules_checked', 0) > 0]
    return service_off and no_sql_tree and bool(checked) and not any(item['odbc_modules'] for item in checked)


def cpu_rates(before, after, seconds):
    prior = before.get('processes', {})
    values = []
    for pid, row in after.get('processes', {}).items():
        prev = prior.get(pid, {})
        if 'cpu_seconds' in row and 'cpu_seconds' in prev:
            delta = row['cpu_seconds'] - prev['cpu_seconds']
            if delta >= 0:
                values.append({'name': row['name'], 'cpu_seconds': delta,
                               'average_cpu_pct_one_core': round(100 * delta / seconds, 3)})
    return values


def milliseconds(seconds):
    return round(seconds * 1000, 3)


async def exercise(argv, cases, customer_ids, args, log, *, backend, sql_service=None):
    output = {'tools': {}, 'extras': {}, 'negatives': {}, 'snapshot_ids': []}
    values = {}
    command, *arguments = argv
    server = StdioServerParameters(command=command, args=arguments, cwd=str(ROOT))
    started = perf_counter()
    task_id = None
    offline_samples = []
    with log.open('x', encoding='utf-8') as errlog:
        try:
            if args.require_sql_stopped:
                offline_samples.append(offline_observation(args.sql_service))
                if offline_samples[-1]['service'] != {'state': 1, 'pid': 0}:
                    raise ValueError('The SQL service must already be stopped for this acceptance mode')
            async with asyncio.timeout(args.session_timeout):
                async with stdio_client(server, errlog=errlog) as (r, w), ClientSession(r, w) as client:
                    await client.initialize()
                    output['startup_ms'] = milliseconds(perf_counter() - started)
                    tools = (await client.list_tools()).tools
                    output['schemas'] = {t.name: t.inputSchema for t in tools}
                    from .history import TOOL as history_tool
                    optional_tools = {history_tool} if backend == 'sqlite' else set()
                    output['catalog_ok'] = set(output['schemas']) - optional_tools == set(cases)
                    output['read_only_annotations'] = all(t.annotations and t.annotations.readOnlyHint is True
                                                          and t.annotations.destructiveHint is False for t in tools)
                    if args.require_sql_stopped:
                        offline_samples.append(offline_observation(args.sql_service))
                    idle = observe(sql_service)
                    output['idle_observation'] = idle
                    workload_start = perf_counter()

                    async def call(name, parameters, expected=None):
                        nonlocal task_id
                        arguments = dict(parameters)
                        if task_id:
                            arguments['task_id'] = task_id
                        query_start = perf_counter()
                        try:
                            response = await client.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=90))
                        except Exception as exc:
                            return {'status': 'FAIL', 'transport_error': type(exc).__name__,
                                    'elapsed_ms': milliseconds(perf_counter() - query_start)}, None
                        elapsed = milliseconds(perf_counter() - query_start)
                        payload = response.structuredContent or {}
                        snapshot_id = payload.get('snapshot_id')
                        if snapshot_id and snapshot_id not in output['snapshot_ids']:
                            output['snapshot_ids'].append(snapshot_id)
                        previous_task = task_id
                        task_id = task_id or payload.get('task_id')
                        error_codes = [item.get('code') for item in payload.get('errors', [])]
                        # Unknown tool names are refused before a snapshot pin is read.
                        valid_receipt = RECEIPT <= set(payload) and (
                            previous_task is None or previous_task == payload.get('task_id') or
                            (expected == 'UNKNOWN_TOOL' and payload.get('task_id') is None))
                        expected_result = ((response.isError and expected in error_codes) if expected else
                                           (not response.isError and payload.get('query_status') == 'SUCCESS'))
                        success = valid_receipt and expected_result
                        data = payload.get('data')
                        if success and expected is None and name == STATUS:
                            success = (data.get('access_mode') == 'READ_ONLY' and data.get('is_sysadmin') is False
                                       and data.get('database_state') == 'ONLINE')
                            expected_reader = 'crm_ai_reader' if backend == 'sql' else 'sqlite_readonly'
                            success = success and data.get('reader_name') == expected_reader
                        if success and expected is None and name in ('find_customer', 'find_product', 'get_customer_quotes',
                                                'get_customer_contracts'):
                            success = isinstance(data, list) and bool(data)
                        if success and expected is None and name in ('get_quote_details', 'get_contract_details',
                                                'get_customer_contracts_in_year', 'get_customer_contract_items',
                                                'find_product_specifications', 'get_purchase_orders',
                                                'get_purchase_order_details', ORDERS):
                            success = isinstance(data, dict) and bool(data.get('rows'))
                        return {'status': ('BLOCKED_EXPECTED' if expected else 'PASS') if success else 'FAIL',
                                'elapsed_ms': elapsed, 'errors': error_codes, 'query_id': payload.get('query_id'),
                                'valid_receipt': valid_receipt}, payload if success else None

                    for name, parameters in cases.items():
                        runs = [await call(name, parameters, 'RELATIONSHIP_UNVERIFIED' if name == BLOCKED else None)
                                for _ in range(args.repeats)]
                        runs_data = [p for _, p in runs if p is not None]
                        trial_status = [entry['status'] for entry, _ in runs]
                        stable = (len(runs_data) == args.repeats and all(
                            clean(p['data'], status=name == STATUS) == clean(runs_data[0]['data'], status=name == STATUS)
                            for p in runs_data))
                        output['tools'][name] = {
                            'status': trial_status[0] if stable else 'FAIL', 'samples': [entry for entry, _ in runs],
                            'first_ms': runs[0][0]['elapsed_ms'],
                            'hot_median_ms': median(entry['elapsed_ms'] for entry, _ in runs[1:]) if len(runs) > 1 else None,
                        }
                        if runs_data:
                            values[name] = runs_data[0]

                    if history_tool in output['schemas']:
                        sample, history = await call(history_tool, {'limit': 1})
                        sample['status'] = 'PASS' if history and history['data']['total'] == history['data']['snapshot_coverage']['counts']['purchase'] else 'FAIL'
                        output['history_extension'] = sample
                    found = values.get('find_customer', {}).get('data', [])
                    customer_id = cases['get_customer_contracts']['customer_id']
                    customer = next((row for row in found if row.get('customer_id') == customer_id), None)
                    if customer and customer.get('customer_alias'):
                        same_session, aliased = await call('get_customer_contracts', {
                            'customer_id': customer['customer_alias'], 'limit': 50,
                        })
                        numeric = values.get('get_customer_contracts')
                        same_session['matches_numeric_id'] = bool(aliased and numeric and
                            clean(aliased['data']) == clean(numeric['data']))
                        output['session_alias'] = same_session

                    for ordinal, customer_id in enumerate(customer_ids, 1):
                        key = f'customer_{ordinal:02d}'
                        scope = {'customer_id': customer_id, **PERIOD}
                        factory_record, factory = await call(FACTORY, scope)
                        output['extras'][key] = {'factory': factory_record, 'detail_pages': []}
                        if factory:
                            values[key + '_factory'] = factory
                        detail = []
                        offset = 0
                        while offset is not None:
                            previous_offset = offset
                            sample, payload = await call(ORDERS, {**scope, 'offset': offset, 'limit': 50})
                            output['extras'][key]['detail_pages'].append(sample)
                            if payload is None:
                                break
                            page = payload['data']
                            detail.extend(page['rows'])
                            offset = page['next_offset']
                            if offset is None:
                                if page['total_rows'] == len(detail) and len({r['purchase_line_id'] for r in detail}) == len(detail):
                                    values[key + '_detail'] = detail
                            elif offset <= previous_offset or offset > 2000:
                                break

                    for label, name, parameters, expected in (
                        ('unapproved_period', Q3, {'year': 2025, 'quarter': 3}, 'UNVERIFIED_OR_INVALID'),
                        ('invalid_quarter', Q3, {'year': 2026, 'quarter': 5}, 'INVALID_ARGUMENTS'),
                        ('invalid_id', ORDERS, {'customer_id': True}, 'INVALID_ARGUMENTS'),
                        ('unknown_alias', 'get_customer_contracts', {'customer_id': 'customer-000000000000000000000000'}, 'UNVERIFIED_OR_INVALID'),
                        ('unknown_tool', 'execute_sql', {}, 'UNKNOWN_TOOL'),
                    ):
                        sample, _ = await call(name, parameters, expected)
                        output['negatives'][label] = sample
                    runtime = perf_counter() - workload_start
                    active = observe(sql_service)
                    if args.require_sql_stopped:
                        offline_samples.append(offline_observation(args.sql_service))
                    output['workload_ms'] = milliseconds(runtime)
                    output['end_observation'] = active
                    output['average_cpu'] = cpu_rates(idle, active, runtime)
                    output['snapshot_consistent'] = len(output['snapshot_ids']) == 1
        except Exception as exc:
            # Backend logs are private. Never copy driver messages or input values to summaries.
            output['session_error'] = type(exc).__name__
    if args.require_sql_stopped:
        try:
            offline_samples.append(offline_observation(args.sql_service))
            output['sql_off_odbc_check'] = len(offline_samples) == 4 and offline_ok(offline_samples)
        except (OSError, WindowsError) as exc:
            output['offline_observation_error'] = type(exc).__name__
            output['sql_off_odbc_check'] = False
        output['offline_samples'] = offline_samples
    for name in cases:
        output['tools'].setdefault(name, {'status': 'NOT_TESTED'})
    return output, values


def review_lines(rows, reference):
    fields = HISTORY_FIELDS.split(',')

    def value(field, raw):
        if raw is not None and field in DECIMAL_FIELDS:
            return Decimal(str(raw))
        if raw is not None and field == 'purchase_date':
            # ODBC evidence writes a space separator while MCP uses ISO T.
            return datetime.fromisoformat(raw)
        return raw

    def indexed(lines):
        result = {}
        for line in lines:
            key = line['purchase_line_id']
            if key in result:
                return None
            result[key] = {field: value(field, line[field]) for field in fields}
        return result

    live = indexed(rows)
    expected = indexed(reference)
    if live is None or expected is None:
        return {'status': 'FAIL', 'reason': 'DUPLICATE_LINE_KEY', 'line_count': len(rows)}
    common = live.keys() & expected.keys()
    mismatched = {field for key in common for field in fields if live[key][field] != expected[key][field]}
    missing, extra = len(expected.keys() - live.keys()), len(live.keys() - expected.keys())
    return {'status': 'PASS' if not (missing or extra or mismatched) and len(expected) == 162 else 'FAIL',
            'line_count': len(live), 'reference_count': len(expected), 'missing': missing, 'extra': extra,
            'mismatched_fields': sorted(mismatched), 'fields_checked': len(fields)}


def business_checks(values, customer_ids, ranked_ids, reference, historical):
    """Check the live tool data against the previously reviewed independent SQL totals."""
    rankings_payload = values.get(Q3, {}).get('data')
    result = {'rankings': 'NOT_TESTED', 'factories_passed': 0, 'top_rank_factories_passed': 0,
              'detail_sets_passed': 0, 'released_lines': {'status': 'NOT_TESTED'}}
    if not rankings_payload:
        return result
    rankings = rankings_payload['rankings']
    result['rank_counts'] = {currency: len(rows) for currency, rows in rankings.items()}
    result['included_lines'] = rankings_payload['classification_scope']['included_lines']
    customers = reference['new_customer_totals']
    ranks_ok = set(rankings) == {'USD', 'EUR', 'CNY'} and result['included_lines'] == 162
    for currency, rows in rankings.items():
        expected = sorted((r for r in customers if r['currency'] == currency),
                          key=lambda r: (-Decimal(r['sales_amount']), r['customer_id']))[:10]
        ranks_ok = ranks_ok and len(rows) == len(expected) and all(
            (a['customer_id'], Decimal(a['sales_amount']), Decimal(a['purchase_amount_rmb']),
             a['actual_order_count'], a['customer_order_count'], a['line_count']) ==
            (b['customer_id'], Decimal(b['sales_amount']), Decimal(b['purchase_amount_rmb']),
             b['orders'], b['customer_orders'], b['lines']) for a, b in zip(rows, expected))
    result['rankings'] = 'PASS' if ranks_ok else 'FAIL'
    historical_rankings = next(row['data'] for row in historical['receipts'] if row['tool'] == Q3)
    historical_reference = historical_rankings.get('evidence')
    active_reference = rankings_payload.get('evidence')
    expected_rankings = clean(historical_rankings)
    if active_reference != historical_reference and isinstance(active_reference, str):
        path = (ROOT / active_reference).resolve()
        if path.is_relative_to(PRIVATE.resolve()) and path.is_file():
            refreshed = read_json(path)
            if (refreshed.get('status') == 'PASS' and
                    refreshed.get('snapshot_id') == values[Q3].get('source_snapshot_id', values[Q3].get('snapshot_id')) and
                    refreshed.get('included_lines') == result['included_lines'] and
                    refreshed.get('historical_queries_rechecked', 0) > 0):
                expected_rankings['evidence'] = active_reference
    mismatch = compare(expected_rankings, clean(rankings_payload))
    result['historical_rank_payload'] = {'status': 'PASS' if mismatch is None else 'FAIL', 'mismatch': mismatch}
    released_lines = []
    actual_distributions = {}
    for i, customer_id in enumerate(customer_ids, 1):
        key = f'customer_{i:02d}'
        expected = sorted((r for r in reference['new_factory_totals'] if r['customer_id'] == customer_id),
                          key=lambda r: (-Decimal(r['purchase_amount_rmb']), r['factory_id']))
        total = sum(Decimal(r['purchase_amount_rmb']) for r in expected)
        factory = values.get(key + '_factory', {}).get('data')
        if factory:
            rows = factory['factories']
            totals_ok = (Decimal(factory['customer_purchase_total_rmb']) == total and
                         len(rows) == min(len(expected), 3) and factory['total_factories'] == len(expected))
            for a, b in zip(rows, expected[:3]):
                amount = Decimal(b['purchase_amount_rmb'])
                qty = {q['unit'] or '未填': Decimal(q['quantity']) for q in reference['new_quantity_totals']
                       if q['customer_id'] == customer_id and q['factory_id'] == b['factory_id']}
                totals_ok = totals_ok and (a['factory_id'], Decimal(a['purchase_amount_rmb']), a['actual_order_count']) == (
                    b['factory_id'], amount, b['orders']) and {unit: Decimal(n) for unit, n in a['quantities'].items()} == qty
                if total:
                    totals_ok = totals_ok and Decimal(a['share_of_customer_procurement_pct']) == (amount * 100 / total).quantize(Decimal('.0001'))
            result['factories_passed'] += bool(totals_ok)
            if customer_id in ranked_ids:
                result['top_rank_factories_passed'] += bool(totals_ok)
                actual_distributions[customer_id] = clean(factory)
        detail = values.get(key + '_detail')
        if detail is not None:
            released_lines.extend(detail)
            detail_ok = sum(Decimal(r['purchase_amount_rmb']) for r in detail) == total
            for row in detail:
                allocated = (Decimal(row['original_sales_line_amount']) * Decimal(row['released_standard_quantity']) /
                             Decimal(row['original_sales_standard_quantity'])).quantize(Decimal('.0001'))
                detail_ok = detail_ok and allocated == Decimal(row['sales_amount']) and '2026-07-01' <= row['purchase_date'] < '2026-10-01'
            result['detail_sets_passed'] += bool(detail_ok)
    result['released_lines'] = review_lines(released_lines, reference['official_detail_rows'])
    summary = values.get(FACTORY_SUMMARY, {}).get('data')
    if summary:
        distributions = {item['customer_id']: clean(item) for item in summary['factory_distributions']}
        summary_ok = (distributions.keys() == set(ranked_ids) and
                      len(summary['factory_distributions']) == len(ranked_ids) and
                      distributions == actual_distributions and clean(summary['rankings']) == clean(rankings_payload))
        result['factory_summary'] = 'PASS' if summary_ok else 'FAIL'
    else:
        result['factory_summary'] = 'NOT_TESTED'
    return result


def file_sizes(paths):
    sizes = []
    for path in paths:
        try:
            sizes.append(path.stat().st_size)
        except OSError:
            sizes.append(None)
    return {'file_count': len(paths), 'observed_bytes': sizes, 'total_bytes': sum(sizes) if sizes and None not in sizes else None}


async def main(args, run):
    previous = read_json(PRIVATE / 'analysis/v10-current-run.json')
    historical_run = Path(previous['run'])
    if not historical_run.is_dir():
        historical_run = PRIVATE / 'analysis' / historical_run.name
    historical = read_json(historical_run / 'mcp-business-acceptance.json')
    reference = read_json(PRIVATE / 'analysis/v10-business/verify-reader.json')['queries']
    cases = case_inputs(historical)
    ranked_ids = {r['customer_id'] for rows in historical['rankings']['rankings'].values() for r in rows}
    customer_ids = sorted({row['customer_id'] for row in reference['official_detail_rows']})
    sqlite_argv = read_json(args.sqlite_command_json) if args.sqlite_command_json else [
        sys.executable, '-m', 'sqlite_backend', 'serve', '--state-dir', str(args.state_dir)]
    sql_argv = read_json(args.sql_command_json) if args.sql_command_json else [
        'powershell.exe', '-NoProfile', '-File', str(ROOT / 'scripts/start-reader.ps1'), '-Action', 'SqlMcp']
    report = {'created_at': datetime.now(timezone.utc).isoformat(), 'result': 'PARTIAL', 'repeats': args.repeats,
              'ranked_customers': len(ranked_ids), 'released_line_customers': len(customer_ids),
              'cases': len(cases), 'backend': {},
              'files': {'sql': file_sizes(args.sql_data_file), 'sqlite': file_sizes(args.sqlite_db)},
              'scope': 'Fresh MCP processes on the same computer. OS caches were not flushed. '
                       'This harness observes service state and never controls it.',
              'accio_real_call': 'NOT_TESTED', 'full_update_elapsed': 'Measured separately by importer/update report'}
    values = {}
    for name, command in [('sql', sql_argv), ('sqlite', sqlite_argv)]:
        if (name == 'sql' and args.sqlite_only) or (name == 'sqlite' and args.sql_only):
            continue
        if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
            raise ValueError('Command files must contain a nonempty JSON string array')
        section, values[name] = await exercise(command, cases, customer_ids, args, run / (name + '.stderr.log'),
                                               backend=name, sql_service=args.sql_service if name == 'sql' else None)
        section['independent_sql_reference'] = business_checks(values[name], customer_ids, ranked_ids, reference, historical)
        report['backend'][name] = section

    matches = {}
    sql, sqlite = values.get('sql', {}), values.get('sqlite', {})
    for name in sorted(set(cases) | set(sql) | set(sqlite)):
        if name not in sql or name not in sqlite:
            matches[name] = {'status': 'NOT_COMPARED'}
            continue
        if name.endswith('_detail'):
            left, right = sql[name], sqlite[name]
        else:
            # Data results and source version, not random request IDs or physical engine fields.
            left, right = sql[name]['data'], sqlite[name]['data']
            versions = ('business_rule_version', 'mapping_version', 'database_version', 'data_cutoff')
            sqlite_source = sqlite[name].get('source_snapshot_id', sqlite[name].get('snapshot_id'))
            if sqlite_source != sql[name].get('snapshot_id') or any(sql[name].get(key) != sqlite[name].get(key) for key in versions):
                matches[name] = {'status': 'FAIL', 'mismatch': ['snapshot_or_rule_version']}
                continue
        mismatch = compare(clean(left, status=name == STATUS), clean(right, status=name == STATUS))
        if mismatch is None and name != STATUS and not name.endswith('_detail'):
            fields = ('query_status', 'date_range', 'currency', 'units', 'source_tables', 'source_fields',
                      'source_record_count', 'matched_count', 'unmatched_count', 'duplicate_count', 'validation_status')
            for field in fields:
                if sql[name].get(field) != sqlite[name].get(field):
                    mismatch = ('receipt', field)
                    break
        matches[name] = {'status': 'PASS'} if mismatch is None else {'status': 'FAIL', 'mismatch': list(mismatch)}
    report['live_comparison'] = matches
    sections = report['backend']
    report['schemas_equal'] = ('sql' in sections and 'sqlite' in sections and bool(sections['sql'].get('schemas')) and
                               sections['sql'].get('schemas') == {k: v for k, v in sections['sqlite'].get('schemas', {}).items()
                                                                  if k in cases})
    all_extra = {f'customer_{n:02d}_{suffix}' for n in range(1, len(customer_ids) + 1) for suffix in ('factory', 'detail')}
    health = {}
    for name, section in sections.items():
        checks = section['independent_sql_reference']
        passed = all(section.get(key) for key in ('catalog_ok', 'read_only_annotations', 'snapshot_consistent'))
        passed = passed and len(section['negatives']) == 5 and all(v['status'] == 'BLOCKED_EXPECTED' for v in section['negatives'].values())
        passed = passed and bool(section.get('session_alias', {}).get('matches_numeric_id'))
        passed = passed and all(section['tools'].get(k, {}).get('status') == ('BLOCKED_EXPECTED' if k == BLOCKED else 'PASS') for k in cases)
        passed = passed and checks['rankings'] == checks.get('factory_summary') == checks['released_lines']['status'] == 'PASS'
        passed = passed and checks.get('historical_rank_payload', {}).get('status') == 'PASS'
        passed = passed and checks['top_rank_factories_passed'] == len(ranked_ids)
        passed = passed and checks['factories_passed'] == checks['detail_sets_passed'] == len(customer_ids)
        passed = passed and section.get('history_extension', {}).get('status', 'PASS') == 'PASS'
        passed = passed and (not args.require_sql_stopped or section.get('sql_off_odbc_check'))
        health[name] = 'PASS' if passed else 'FAIL'
    report['backend_health'] = health
    if args.sqlite_only and health.get('sqlite') == 'PASS':
        report['result'] = 'PASS_REAL_SQLITE_SQL_OFF' if args.require_sql_stopped else 'PASS_REAL_SQLITE_AGAINST_REFERENCE'
    elif args.sql_only and health.get('sql') == 'PASS':
        report['result'] = 'PASS_REAL_SQL_AGAINST_REFERENCE'
    elif report['schemas_equal'] and set(health.values()) == {'PASS'} and all(
            matches.get(k, {}).get('status') == 'PASS' for k in set(cases) | all_extra):
        report['result'] = 'PASS_REAL_MCP_PARITY'
    for section in sections.values():
        section.pop('schemas', None)
    return report


def entry():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=PRIVATE / 'sqlite-v1')
    parser.add_argument('--sqlite-command-json', type=Path)
    parser.add_argument('--sql-command-json', type=Path)
    only = parser.add_mutually_exclusive_group()
    only.add_argument('--sqlite-only', action='store_true', help='Use historical SQL aggregates without claiming live parity')
    only.add_argument('--sql-only', action='store_true', help='Measure the retained SQL Server fallback independently')
    parser.add_argument('--require-sql-stopped', action='store_true',
                        help='With --sqlite-only, verify SCM state and loaded libraries without controlling the service')
    parser.add_argument('--sql-service', default='MSSQL$SQLEXPRESS')
    parser.add_argument('--sql-data-file', type=Path, action='append', default=[])
    parser.add_argument('--sqlite-db', type=Path, action='append', default=[])
    parser.add_argument('--repeats', type=int, choices=range(1, 11), default=2)
    parser.add_argument('--session-timeout', type=float, default=420)
    args = parser.parse_args()
    if args.require_sql_stopped and not args.sqlite_only:
        parser.error('--require-sql-stopped requires --sqlite-only')
    run = PRIVATE / 'sqlite-acceptance' / uuid4().hex
    run.mkdir(parents=True, exist_ok=False)
    try:
        report = asyncio.run(main(args, run))
    except Exception as exc:
        report = {'result': 'PARTIAL', 'runner_error': type(exc).__name__}
    with (run / 'acceptance.json').open('x', encoding='utf-8') as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps({'result': report['result'], 'report': str(run / 'acceptance.json')}, ensure_ascii=False))
    return 0 if report['result'].startswith('PASS_REAL_') else 1


if __name__ == '__main__':
    raise SystemExit(entry())
