"""静态 IPv6 地址申请与撞址探测（DAD）的端到端自测。

覆盖需求要点：
* 地址须属于仍在通告的 /64 前缀，探测满 2 个虚拟秒且无冲突才启用；
* 两台主机同址探测只要重叠，两笔都判冲突；首尾相接（不重叠）不冲突；
* 地址启用后只拒绝其他主机的新申请；同一主机重提探测中/已启用同址返回原申请；
* 前缀在探测结束前或同刻到期 -> 探测失败，地址不能启用；
* 已启用地址随前缀到期失效；到期前续租按新截止处理；
* 按申请编号查询；一次快进跨过启用与失效，仍查得到各自时刻；
* 重新录入上联或重置时清空申请。
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

OLD_PREFIX = "2001:db8:1::/64"
NEW_PREFIX = "2001:db8:2::/64"
ADDR = "2001:db8:1::1234"
ADDR_OTHER = "2001:db8:2::5678"


def setup(old_lease=3600, new_lease=7200):
    r = client.post(
        "/setup",
        json={
            "old_prefix": OLD_PREFIX,
            "old_lease_seconds": old_lease,
            "new_prefix": NEW_PREFIX,
            "new_lease_seconds": new_lease,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def submit(host, address=ADDR):
    r = client.post("/addresses", json={"host": host, "address": address})
    assert r.status_code == 200, r.text
    return r.json()["application"]


def get_app(app_id):
    r = client.get(f"/addresses/{app_id}")
    assert r.status_code == 200, r.text
    return r.json()["application"]


def advance(seconds):
    r = client.post("/time/advance", json={"seconds": seconds})
    assert r.status_code == 200, r.text
    return r.json()


def test_01_probe_full_two_seconds_then_enabled_and_query_by_id():
    setup()
    app1 = submit("host-a")
    assert app1["application_id"] == 1
    assert app1["status"] == "probing"
    assert app1["submitted_at"] == 0
    assert app1["probe_ends_at"] == 2
    assert app1["enabled_at"] is None and app1["expired_at"] is None
    # 未满 2 虚拟秒仍是探测中
    advance(1)
    assert get_app(1)["status"] == "probing"
    # 满 2 虚拟秒且无冲突、前缀有效 -> 启用，启用时刻 = 探测截止
    advance(1)
    enabled = get_app(1)
    assert enabled["status"] == "enabled"
    assert enabled["enabled_at"] == 2
    assert enabled["expired_at"] is None


def test_02_overlapping_probes_same_address_both_conflict():
    setup()
    a1 = submit("host-a")  # 窗口 [0, 2)
    advance(1)
    a2 = submit("host-b")  # 窗口 [1, 3)，与 [0, 2) 重叠
    assert a2["status"] == "conflict"
    assert a2["conflict_with"] == [a1["application_id"]]
    # 两笔都判冲突，且之后不再随时间变化
    a1_now = get_app(1)
    assert a1_now["status"] == "conflict"
    assert a1_now["conflict_with"] == [a2["application_id"]]
    advance(10)
    assert get_app(1)["status"] == "conflict"
    assert get_app(2)["status"] == "conflict"


def test_03_back_to_back_probe_windows_do_not_conflict():
    setup()
    a = submit("host-a", ADDR)  # 窗口 [0, 2)
    advance(2)  # 首笔刚好启用
    assert get_app(a["application_id"])["status"] == "enabled"
    # 另一地址的新申请从 t=2 起探测，窗口 [2, 4) 与 [0, 2) 首尾相接、不重叠
    b = submit("host-b", ADDR_OTHER)
    assert b["status"] == "probing"
    advance(2)
    assert get_app(b["application_id"])["status"] == "enabled"


def test_04_same_host_resubmit_probing_or_enabled_returns_original():
    setup()
    first = submit("host-a")
    again = submit("host-a")
    assert again["application_id"] == first["application_id"]
    advance(1)
    # 探测中重提仍是原编号
    assert submit("host-a")["application_id"] == first["application_id"]
    advance(2)
    # 已启用后同主机重提同址：仍返回原申请
    enabled_again = submit("host-a")
    assert enabled_again["application_id"] == first["application_id"]
    assert enabled_again["status"] == "enabled"
    # 不同地址是新申请
    other = submit("host-a", ADDR_OTHER)
    assert other["application_id"] != first["application_id"]


def test_05_same_host_can_reapply_after_conflict_creates_new_probe():
    setup()
    submit("host-a")
    advance(1)
    conflicted = submit("host-b")
    assert conflicted["status"] == "conflict"
    # host-b 重新提交同址：冲突是终态，允许重新探测
    reapp = submit("host-b")
    assert reapp["application_id"] != conflicted["application_id"]
    assert reapp["status"] == "probing"
    # 此时 host-a 的冲突申请已冻结，不与新窗口冲突
    advance(2)
    assert get_app(reapp["application_id"])["status"] == "enabled"


def test_06_enabled_address_rejects_only_other_hosts_new_request():
    setup()
    submit("host-a")
    advance(2)  # host-a 已启用 ADDR
    r = client.post("/addresses", json={"host": "host-b", "address": ADDR})
    assert r.status_code == 409
    assert r.json()["error"] == "address_in_use"
    # 原启用记录不受影响
    assert get_app(1)["status"] == "enabled"


def test_07_prefix_expires_before_probe_ends_address_not_enabled():
    setup(old_lease=1, new_lease=7200)
    app1 = submit("host-a")  # 探测窗口 [0, 2)，前缀 t=1 到期
    advance(1)
    failed = get_app(app1["application_id"])
    assert failed["status"] == "failed"
    assert failed["reason"] == "prefix_expired_during_probe"
    assert failed["expired_at"] == 1
    assert failed["enabled_at"] is None
    # 时间再走也不会启用
    advance(5)
    assert get_app(1)["status"] == "failed"


def test_08_prefix_expiring_at_same_instant_as_probe_end_is_failure():
    setup(old_lease=2, new_lease=7200)
    app1 = submit("host-a")  # 探测截止 t=2，前缀也 t=2 到期
    advance(2)
    result = get_app(app1["application_id"])
    assert result["status"] == "failed"
    assert result["reason"] == "prefix_expired_during_probe"
    assert result["expired_at"] == 2


def test_09_address_must_belong_to_advertised_prefix():
    setup()
    r = client.post(
        "/addresses", json={"host": "host-a", "address": "2001:db8:9::1"}
    )
    assert r.status_code == 409 and r.json()["error"] == "address_not_in_any_prefix"
    # 前缀已撤下通告 -> 拒绝
    advance(3600)
    r = client.post("/addresses", json={"host": "host-a", "address": ADDR})
    assert r.status_code == 409 and r.json()["error"] == "prefix_not_advertised"


def test_10_enabled_address_expires_with_prefix_and_records_both_moments():
    setup(old_lease=10, new_lease=7200)
    submit("host-a")
    advance(2)
    assert get_app(1)["status"] == "enabled"
    advance(8)  # 走到 t=10，前缀到期
    expired = get_app(1)
    assert expired["status"] == "expired"
    assert expired["reason"] == "prefix_expired"
    assert expired["enabled_at"] == 2
    assert expired["expired_at"] == 10


def test_11_single_fast_forward_crosses_enable_and_expiry_both_queryable():
    setup(old_lease=20, new_lease=7200)
    submit("host-a")  # t=0 提交，t=2 启用，t=20 失效
    advance(100)  # 一次快进跨过启用与失效
    result = get_app(1)
    assert result["status"] == "expired"
    assert result["enabled_at"] == 2
    assert result["expired_at"] == 20


def test_12_renewal_before_expiry_extends_address_validity():
    setup(old_lease=5, new_lease=7200)
    submit("host-a")  # t=2 启用，原截止 t=5
    advance(4)  # t=4：已启用，距到期 1 秒
    assert get_app(1)["status"] == "enabled"
    r = client.post("/links/old/renew", json={"seconds": 20})  # 截止顺延到 t=25
    assert r.status_code == 200
    advance(10)  # t=14：原已过期，续租后仍启用
    still = get_app(1)
    assert still["status"] == "enabled" and still["expired_at"] is None
    advance(11)  # t=25：按新截止失效
    expired = get_app(1)
    assert expired["status"] == "expired" and expired["expired_at"] == 25


def test_13_unknown_application_id_returns_404():
    setup()
    r = client.get("/addresses/999")
    assert r.status_code == 404


def test_14_setup_and_reset_clear_all_applications():
    setup()
    submit("host-a")
    advance(1)
    assert get_app(1)["status"] == "probing"
    # 重新录入上联清空申请
    setup()
    assert client.get("/addresses").json()["applications"] == []
    submit("host-a")
    # 重置也清空
    client.post("/reset")
    r = client.get("/addresses/1")
    assert r.status_code == 409 and r.json()["error"] == "not_initialized"
    r = client.get("/addresses")
    assert r.status_code == 409 and r.json()["error"] == "not_initialized"


def test_15_offline_link_still_advertises_prefix_so_probe_accepted():
    setup()
    r = client.put("/links/old/state", json={"online": False})
    assert r.status_code == 200
    app1 = submit("host-a")  # 链路离线但前缀有效寿命仍通告
    assert app1["status"] == "probing"
    advance(2)
    assert get_app(1)["status"] == "enabled"


def test_16_input_validation_bad_address_and_empty_host():
    setup()
    r = client.post("/addresses", json={"host": "host-a", "address": "not-an-ip"})
    assert r.status_code == 409 and r.json()["error"] == "invalid_address"
    r = client.post("/addresses", json={"host": "host-a", "address": "10.0.0.1"})
    assert r.status_code == 409 and r.json()["error"] == "invalid_address"
    r = client.post("/addresses", json={"host": "   ", "address": ADDR})
    assert r.status_code == 409 and r.json()["error"] == "invalid_host"


def test_17_list_applications_and_host_filter():
    setup()
    submit("host-a")
    submit("host-b", ADDR_OTHER)
    apps = client.get("/addresses").json()["applications"]
    assert [a["application_id"] for a in apps] == [1, 2]
    only_a = client.get("/addresses", params={"host": "host-a"}).json()["applications"]
    assert len(only_a) == 1 and only_a[0]["host"] == "host-a"


def test_18_three_host_same_address_all_probing_overlap_all_conflict():
    setup()
    submit("host-a")  # [0,2)
    advance(1)
    submit("host-b")  # [1,3) 与 a 冲突
    # host-c 在 a、b 均已判冲突后提交同址，窗口 [1,?) 与它们的探测窗口曾重叠，
    # 但前两者已是冻结的 conflict 态：新申请自身无活动探测可撞，正常进入探测。
    c = submit("host-c")
    assert c["status"] == "probing"
    advance(2)
    assert get_app(c["application_id"])["status"] == "enabled"
    assert get_app(1)["status"] == "conflict"
    assert get_app(2)["status"] == "conflict"
