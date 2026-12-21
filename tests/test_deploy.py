

def test_pool_alert_min_is_tracked_for_drift():
    """**`pool_alert_min` 必须在漂移清单里**（v0.2.203）。

    `config/strategy.yaml` 是保留在站点的（运维在上面标定因子）。实测：
    仓库把 `pool_alert_min` 从 30 改成 3、代码换成相对判据，站点仍是 30，
    于是这个修复**在线上完全没生效**——12-03、12-04 照样每天报一次，
    日志和代码都看不出问题，最后还是靠"怎么修了还报"才反查出来。
    """
    from scripts.deploy import _DRIFT_KEYS

    assert ("config/strategy.yaml", "universe.pool_alert_min") in _DRIFT_KEYS


def _raw(**files):
    return "\n".join(f"@@FILE {rel}\n{body}" for rel, body in files.items())


def test_drift_report_catches_an_unregistered_key_difference():
    """**没登记过的键也必须报**（v0.2.204）。

    登记制的漏法很实在：仓库改了 `universe.pool_alert_min`，站点仍是旧值，
    它不在 `_DRIFT_KEYS` 里，于是部署一路绿灯、日志干净，修复在线上完全没生效
    ——直到有人问"怎么修了还在报"才反查出来。白名单制下，新增键默认参与比较。
    """
    from scripts.deploy import config_drift_report

    from scripts.deploy import _DRIFT_KEYS

    # 用一个**不在登记表里**的键，才验得到"整份对比"这条新路径
    assert ("config/strategy.yaml", "universe.pool_top_n") not in _DRIFT_KEYS
    repo = __import__("pathlib").Path("config/strategy.yaml").read_text(encoding="utf-8")
    site = repo.replace("pool_top_n: 100", "pool_top_n: 7")
    report = config_drift_report(_raw(**{"config/strategy.yaml": site}))
    assert "universe.pool_top_n" in report, "整份对比没抓到未登记的键"
    assert "7" in report, "报出来却没说站点实际值"


def test_drift_report_ignores_site_owned_keys():
    """站点自有的键（地址/域名）不该天天喊漂移。"""
    from scripts.deploy import config_drift_report

    body = "public_host: stock.example.net\n"
    report = config_drift_report(_raw(**{"config/notify.yaml": body}))
    assert "public_host" not in report


def test_drift_report_does_not_throw_on_broken_yaml():
    """提示模块永远不能把成功的部署翻成失败。"""
    from scripts.deploy import config_drift_report

    assert config_drift_report(_raw(**{"config/notify.yaml": "a: [unclosed"})) is not None


def test_drift_report_ignores_ntfy_base_url():
    """ntfy 的对外地址是站点自有值（仓库写 example.com 是占位）。"""
    from scripts.deploy import config_drift_report

    body = "base-url: https://ntfy.example.net\n"
    report = config_drift_report(_raw(**{"deploy/ntfy/server.yml": body}))
    assert "base-url" not in report
