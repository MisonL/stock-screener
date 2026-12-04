

def test_pool_alert_min_is_tracked_for_drift():
    """**`pool_alert_min` 必须在漂移清单里**（v0.2.203）。

    `config/strategy.yaml` 是保留在站点的（运维在上面标定因子）。实测：
    仓库把 `pool_alert_min` 从 30 改成 3、代码换成相对判据，站点仍是 30，
    于是这个修复**在线上完全没生效**——12-03、12-04 照样每天报一次，
    日志和代码都看不出问题，最后还是靠"怎么修了还报"才反查出来。
    """
    from scripts.deploy import _DRIFT_KEYS

    assert ("config/strategy.yaml", "universe.pool_alert_min") in _DRIFT_KEYS
