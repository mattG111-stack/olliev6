from types import SimpleNamespace as NS
from routers.properties import _month_series


def sales(n):
    return [NS(sale_price=1_000_000+i, cv_numeric=1_000_000, days_on_market=30) for i in range(n)]


def test_period_dates_describe_actual_pooled_records_and_monthly_activity():
    months=['2026-01','2026-02','2026-03','2026-04']
    points=_month_series({'2026-01':sales(4),'2026-02':sales(3),'2026-04':sales(2)},months,min_sales=1)
    assert [(p.window_start,p.window_end,p.pooled_sales,p.sales) for p in points]==[
        ('2026-01','2026-01',4,4),('2026-01','2026-02',7,3),
        ('2026-01','2026-03',7,0),('2026-02','2026-04',5,2)]
    assert points[-1].median_days==30


def test_widened_window_reports_actual_dates_instead_of_claiming_three_months():
    months=[f'2026-{m:02}' for m in range(1,7)]
    points=_month_series({m:sales(2) for m in months},months,min_sales=1,target=12,max_window=6)
    assert points[-1].window_start=='2026-01'
    assert points[-1].window_end=='2026-06'
    assert points[-1].pooled_sales==12
    assert points[-1].sales==2


def test_empty_period_has_no_price_verdict_and_keeps_its_dates():
    p=_month_series({},['2026-12'],min_sales=6)[0]
    assert p.median_price is None and p.median_days is None and p.sale_vs_cv is None
    assert p.window_start==p.window_end=='2026-12'
    assert p.pooled_sales==p.sales==0
