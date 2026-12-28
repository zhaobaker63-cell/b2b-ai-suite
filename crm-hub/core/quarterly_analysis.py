"""Verified procurement-release analytics. Fixed templates, Decimal amounts, no SQL input."""
import json
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from contextvars import ContextVar
from contextlib import contextmanager


_evidence = ContextVar("crm_order_evidence", default=None)

@contextmanager
def evidence_scope(evidence):
    token = _evidence.set(evidence)
    try:
        yield
    finally:
        _evidence.reset(token)

def number(value):
    return Decimal(str(value))

def amount(value):
    return format(number(value).quantize(Decimal('.0001'), rounding=ROUND_HALF_UP), 'f')

def period_guard(begin, end):
    evidence=_evidence.get()
    if evidence is None:
        from localdb import ROOT
        evidence=json.loads((ROOT/'private/analysis/order-runtime-evidence.json').read_text(encoding='utf-8'))
    approved = [evidence['approved_period']]
    if [begin,end] not in approved:
        error = ValueError('Requested period has not completed reviewed fixed-analytics validation')
        error.code = 'PERIOD_NOT_APPROVED'
        error.details = {"approved_periods": [
            {"start": item[0], "end_exclusive": item[1]} for item in approved
        ]}
        raise error
    return evidence

def combine(rows, factory=False):
    groups={}
    for row in rows:
        key=(row['customer_id'],row['factory_id']) if factory else (row['currency'],row['customer_id'])
        if key not in groups:
            keep=['customer_id','customer_name']+(['factory_id','factory_name'] if factory else ['currency','country','business_type','customer_created_at'])
            groups[key]={k:row[k] for k in keep}
            groups[key].update(_purchases=set(),_contracts=set(),quantities={},_sales=Decimal(0),_procurement=Decimal(0),line_count=0)
        g=groups[key]
        g['_purchases'].update(int(x) for x in row['purchase_ids'].split(',') if x)
        g['_contracts'].update(int(x) for x in row['contract_ids'].split(',') if x)
        unit=row['quantity_unit'] or '未填'
        g['quantities'][unit]=amount(number(g['quantities'].get(unit,0))+number(row['quantity']))
        g['_sales']+=number(row.get('sales_amount',0))
        g['_procurement']+=number(row['purchase_amount_rmb'])
        g['line_count']+=row['line_count']
    result=[]
    for g in groups.values():
        g['actual_order_count']=len(g['_purchases'])
        g['customer_order_count']=len(g['_contracts'])
        g['purchase_ids']=sorted(g.pop('_purchases'));g['contract_ids']=sorted(g.pop('_contracts'))
        g['sales_amount']=amount(g.pop('_sales'));g['purchase_amount_rmb']=amount(g.pop('_procurement'))
        if not factory and hasattr(g.get('customer_created_at'), 'isoformat'):
            g['customer_created_at']=g['customer_created_at'].isoformat()
        result.append(g)
    return result

def summary(read, begin, end, limit=10):
    evidence=period_guard(begin,end)
    rows=read('get_quarterly_top_customers',[begin,end],50)
    if len(rows)>=50:
        error = ValueError('Summary row cap reached; refuse an incomplete ranking')
        error.code = 'ROW_CAP_REACHED'
        error.details = {"scope": "fixed quarterly ranking", "row_cap": 50}
        raise error
    grouped=defaultdict(list)
    for row in combine(rows):
        grouped[row['currency']].append(row)
    for currency,values in grouped.items():
        values.sort(key=lambda r:(-number(r['sales_amount']),r['customer_id']))
        for i,row in enumerate(values,1):row['rank']=i
        grouped[currency]=values[:limit]
    return {'status':'OK','zero_hit':not any(grouped.values()),'period_start':begin,'period_end_exclusive':end,
        'date_basis':'purchase_order_date','actual_order_basis':'approved procurement release',
        'sales_amount_basis':'original sales line FCTotalPrice * released standard quantity / original sales standard quantity',
        'purchase_amount_basis':'purchase detail TotalPrice in CNY; user-confirmed, no exchange conversion',
        'rankings':dict(grouped),'preferred_currency':'USD','mixed_currency_ranking':None,
        'quantity_basis':'original purchase units grouped; blank remains 未填',
        'classification_scope':evidence['classification_scope'],'evidence':evidence['report_reference']}

def factory_distribution(read, customer_id, begin, end):
    period_guard(begin,end)
    rows=read('get_customer_factory_distribution',[begin,end,customer_id],50)
    if len(rows)>=50:
        error = ValueError('Factory summary row cap reached')
        error.code = 'ROW_CAP_REACHED'
        error.details = {"scope": "fixed factory ranking", "row_cap": 50}
        raise error
    values=combine(rows,factory=True)
    values.sort(key=lambda r:(-number(r['purchase_amount_rmb']),r['factory_id']))
    total=sum((number(r['purchase_amount_rmb']) for r in values),Decimal(0))
    for i,row in enumerate(values,1):
        row.pop('sales_amount')
        row['rank']=i
        row['share_of_customer_procurement_pct']=format((number(row['purchase_amount_rmb'])*100/total).quantize(Decimal('.0001')),'f') if total else None
    return {'status':'OK','zero_hit':len(values)==0,'customer_id':customer_id,'currency':'CNY',
        'customer_purchase_total_rmb':amount(total),'total_factories':len(values),'factories':values[:3],
        'allocation_basis':'each purchase detail assigned through its explicit source sales line, never the purchase header total'}

def customer_orders(read, customer_id, begin, end, limit=50, offset=0):
    period_guard(begin,end)
    rows=read('get_customer_category_orders',[begin,end,customer_id,offset,limit],limit)
    total=rows[0]['total_rows'] if rows else (0 if offset == 0 else None)
    return {'status':'OK','zero_hit':total==0,'customer_id':customer_id,'rows':rows,'returned':len(rows),'total_rows':total,
        'offset':offset,'next_offset':offset+len(rows) if total is not None and offset+len(rows)<total else None,
        'total_rows_known':total is not None,
        'sources':{'purchase':'Stock_Info / Stock_Product_Info / Stock_Product_InfoBase',
                   'sales':'Contract_Info / Contract_Product_Info / Contract_Product_InfoEx'},
        'sales_amount_is_allocation':True,'purchase_currency':'CNY'}
