from scripts.fetch_zz_themes import interval
import pytest

def test_initial_members():
    board=dict(date_in="2014-03-01",membership_coverage_start="2015-01-05")
    assert interval(board,dict(time_in="2005-01-01",time_out="2015-01-07"),"2016-01-01")==("2015-01-05","2015-01-06")
    assert interval(board,dict(time_in="2015-01-08",time_out=None),"2016-01-01")==("2015-01-08","2016-01-01")
    with pytest.raises(ValueError):
        interval(board,dict(time_in="2015-01-08",time_out="bad"),"2016-01-01")

def test_explicit_theme_two_day_history():
    import pandas as pd
    from a_share_quant.strategies.hype_watch import HypeWatchStrategy
    symbols = ["600001","600002","600003"]
    dates = pd.bdate_range("2020-01-01", periods=4)
    themes = pd.DataFrame(dict(symbol=symbols,theme="T",start_date=dates[0]))
    bars = pd.DataFrame([dict(symbol=s,trade_date=t,close=p,adj_close=p,limit_up=11,amount=100)
                         for t,p in zip(dates,[8,9,10,11]) for s in symbols])
    def make():
        return HypeWatchStrategy(theme_map=themes,benchmark=pd.Series(100,index=dates))
    a,b=make(),make()
    expected=a.generate_target(dates[-1],bars,symbols)
    assert expected.weights
    assert b.history_sessions == 2
    assert b.generate_target(dates[-1],bars.tail(6),symbols).weights == expected.weights
    pd.testing.assert_frame_equal(pd.DataFrame(a.signal_log),pd.DataFrame(b.signal_log),check_exact=True)
