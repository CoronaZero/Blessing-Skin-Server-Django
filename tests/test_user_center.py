"""用户中心 API 测试（TDD 先行）。

对照原版 UserController / PlayerController / ClosetController / ReportController：
- /user/profile         GET 页 / POST 修改资料（nickname/password/email/delete）
- /user/players         角色列表/添加/删除/改名/设置皮肤
- /user/closet          衣柜列表/添加/重命名/删除
- /user/notification    通知列表/已读
- /user/report          提交举报
- /user/sign            每日签到
"""

import pytest
from django.utils import timezone

from accounts.models import User
from moderation.models import Report
from notifications.models import Notification
from players.models import Player
from textures.models import Texture

pytestmark = pytest.mark.django_db


@pytest.fixture()
def user():
    return User.objects.create_user(
        email="u@x.com", nickname="OriginalNick", password="password8", score=50
    )


@pytest.fixture()
def client_logged(client, user):
    client.force_login(user)
    return client


# ---- BS_USER 注入通道（<script> 上下文）安全 ----


class TestBsUserJsonEscaping:
    """base.html 以 |safe 注入 window.BS_USER：json.dumps 不转义 < > &，
    昵称等用户可控字段携带 </script> 即逃逸脚本块，须以 \\u003c 系列转义。"""

    def test_script_breakout_escaped_and_semantics_kept(self, client_logged, user):
        user.nickname = "</script><svg onload=alert(1)>"
        user.save(update_fields=["nickname"])
        html = client_logged.get("/user").content.decode()
        # 未转义的逃逸载荷不得出现在响应中
        assert "<svg onload" not in html
        assert "</script><svg" not in html
        # 转义标记存在，且 JSON 语义不变（JS 解析后仍是原昵称）
        assert "\\u003c" in html
        import json
        import re

        m = re.search(r"window\.BS_USER = (.*?);</script>", html)
        assert m, "BS_USER 注入块缺失"
        assert json.loads(m.group(1))["nickname"] == "</script><svg onload=alert(1)>"

    def test_profile_page_uses_same_escaping(self, client_logged, user):
        user.nickname = "a<b>c&d"
        user.save(update_fields=["nickname"])
        html = client_logged.get("/user/profile").content.decode()
        assert "a\\u003cb\\u003ec\\u0026d" in html


# ---- 资料修改 ----


class TestProfile:
    def test_anonymous_get_redirects_to_login(self, client):
        """匿名访问资料页跳登录（此前因 bs_user_json(AnonymousUser) 抛 500）。"""
        resp = client.get("/user/profile")
        assert resp.status_code == 302
        assert "/auth/login" in resp["Location"]

    def test_change_email_rejects_invalid_format(self, client_logged):
        """邮箱格式校验走 EmailValidator（此前仅查含 @）。"""
        for bad in ("no-at-sign", "a@b", "a@b.", "<svg>@x.com", "x" * 101):
            resp = client_logged.post("/user/profile", {
                "action": "email", "email": bad, "password": "password8",
            })
            assert resp.json()["code"] == 1, bad
        assert User.objects.count() == 1  # 原账号邮箱未被污染

    @pytest.mark.parametrize("bad", [
        "bad-email",      # 无 @
        "a@b",            # 含 @ 但域名无点（旧校验放行、EmailValidator 拒绝）
        "<svg>@x.com",    # 注入字符
        "x" * 101 + "@x.com",  # 超模型列上限
    ])
    def test_register_rejects_invalid_email(self, client, bad):
        resp = client.post("/auth/register", {
            "email": bad, "password": "password8", "nickname": "N",
        })
        assert resp.json()["code"] == 1
        assert User.objects.count() == 0

    def test_change_nickname(self, client_logged, user):
        resp = client_logged.post(
            "/user/profile", {"action": "nickname", "new_nickname": "NewNick"}
        )
        assert resp.json()["code"] == 0
        user.refresh_from_db()
        assert user.nickname == "NewNick"

    def test_change_nickname_length_limit(self, client_logged):
        """昵称长度上限 32（原版 nickname varchar 语义 + 安全审查修复）。"""
        resp = client_logged.post(
            "/user/profile", {"action": "nickname", "new_nickname": "长" * 50}
        )
        assert resp.json()["code"] == 1

    def test_change_password_requires_current(self, client_logged, user):
        resp = client_logged.post("/user/profile", {
            "action": "password",
            "current_password": "wrong-pass",
            "new_password": "newpassword9",
        })
        assert resp.json()["code"] == 1

    def test_change_password_success(self, client_logged, user):
        from yggdrasil.models import YggdrasilToken

        old_token = YggdrasilToken.objects.create(
            owner=user, client_token="legacy", access_token="profile-change-access"
        )
        resp = client_logged.post("/user/profile", {
            "action": "password",
            "current_password": "password8",
            "new_password": "newpassword9",
        })
        assert resp.json()["code"] == 0
        user.refresh_from_db()
        assert user.verify_password("newpassword9")
        assert not YggdrasilToken.objects.filter(pk=old_token.pk).exists()
        # 改密安全提醒通知
        from notifications.models import Notification

        assert Notification.objects.filter(
            recipient=user, title="密码已修改"
        ).exists()

    def test_change_email_conflict(self, client_logged, user):
        User.objects.create_user(email="taken@x.com", nickname="t", password="x")
        resp = client_logged.post("/user/profile", {
            "action": "email", "email": "taken@x.com", "password": "password8",
        })
        assert resp.json()["code"] == 1

    def test_delete_account_requires_password(self, client_logged, user):
        resp = client_logged.post("/user/profile", {
            "action": "delete", "password": "wrong-pass",
        })
        assert resp.json()["code"] == 1
        assert User.objects.filter(uid=user.uid).exists()

    def test_delete_account_cascades(self, client_logged, user):
        Player.objects.create(uid=user, name="DelMe")
        resp = client_logged.post("/user/profile", {
            "action": "delete", "password": "password8",
        })
        assert resp.json()["code"] == 0
        assert not User.objects.filter(uid=user.uid).exists()
        assert not Player.objects.filter(name="DelMe").exists()

    def test_admin_cannot_delete_self(self, client_logged, user):
        user.permission = User.Permission.ADMIN
        user.save()
        resp = client_logged.post("/user/profile", {
            "action": "delete", "password": "password8",
        })
        assert resp.json()["code"] == 1


# ---- 角色管理 ----


class TestPlayers:
    def test_list_players(self, client_logged, user):
        Player.objects.create(uid=user, name="Steve")
        resp = client_logged.get("/user/players", headers={"X-Requested-With": "XMLHttpRequest"})
        assert resp.json()["code"] == 0
        names = [p["name"] for p in resp.json()["data"]]
        assert "Steve" in names

    def test_add_player(self, client_logged, user):
        resp = client_logged.post("/user/players", {"name": "NewPlayer"})
        assert resp.json()["code"] == 0
        assert Player.objects.filter(name="NewPlayer", uid=user).exists()

    def test_add_duplicate_name_rejected(self, client_logged, user):
        Player.objects.create(uid=user, name="Taken")
        resp = client_logged.post("/user/players", {"name": "Taken"})
        assert resp.json()["code"] == 1

    def test_player_limit_per_user(self, client_logged, user):
        """single-player-limit 内嵌能力：option 限制每人角色数。"""
        from options.models import Option

        Option.objects.set("player_limit_per_user", "1")
        Player.objects.create(uid=user, name="First")
        resp = client_logged.post("/user/players", {"name": "Second"})
        assert resp.json()["code"] == 1

    def test_delete_player(self, client_logged, user):
        player = Player.objects.create(uid=user, name="ByeBye")
        resp = client_logged.post(f"/user/players/{player.pid}/delete")
        assert resp.json()["code"] == 0
        assert not Player.objects.filter(pid=player.pid).exists()

    def test_delete_other_users_player_forbidden(self, client_logged, user):
        other = User.objects.create_user(
            email="v@x.com", nickname="v", password="password8"
        )
        player = Player.objects.create(uid=other, name="NotYours")
        resp = client_logged.post(f"/user/players/{player.pid}/delete")
        assert resp.json()["code"] == 1
        assert Player.objects.filter(pid=player.pid).exists()

    def test_rename_player(self, client_logged, user):
        player = Player.objects.create(uid=user, name="OldName")
        resp = client_logged.post(f"/user/players/{player.pid}/name", {"name": "NewName"})
        assert resp.json()["code"] == 0
        player.refresh_from_db()
        assert player.name == "NewName"

    def test_set_skin(self, client_logged, user):
        from textures.storage import texture_storage

        player = Player.objects.create(uid=user, name="SkinTest")
        texture = Texture.objects.create(
            name="t", type="steve", hash="a" * 64, size=1,
            uploader=user, public=True,
        )
        texture_storage.save_bytes(texture.hash, b"png" * 10)
        resp = client_logged.post(f"/user/players/{player.pid}/skin", {
            "tid": texture.tid,
        })
        assert resp.json()["code"] == 0
        player.refresh_from_db()
        assert player.tid_skin == texture


# ---- 衣柜 ----


class TestCloset:
    @pytest.fixture()
    def texture(self, user):
        return Texture.objects.create(
            name="公共皮肤", type="steve", hash="b" * 64, size=1,
            uploader=user, public=True,
        )

    def test_list_empty(self, client_logged):
        resp = client_logged.get("/user/closet", headers={"X-Requested-With": "XMLHttpRequest"})
        assert resp.json()["code"] == 0
        assert resp.json()["data"] == []

    def test_add_to_closet(self, client_logged, user, texture):
        resp = client_logged.post("/user/closet", {
            "tid": texture.tid, "name": "备注名",
        })
        assert resp.json()["code"] == 0
        item = user.closet.first()
        assert item.texture == texture
        assert item.item_name == "备注名"

    def test_add_to_closet_score_cost(self, client_logged, user, texture):
        from options.models import Option

        Option.objects.set("score_per_closet_item", "5")
        before = user.score
        resp = client_logged.post("/user/closet", {"tid": texture.tid})
        assert resp.json()["code"] == 0
        user.refresh_from_db()
        assert user.score == before - 5

    def test_duplicate_closet_rejected(self, client_logged, user, texture):
        client_logged.post("/user/closet", {"tid": texture.tid})
        resp = client_logged.post("/user/closet", {"tid": texture.tid})
        assert resp.json()["code"] == 1

    def test_rename_closet_item(self, client_logged, user, texture):
        from textures.models import ClosetItem

        ClosetItem.objects.create(owner=user, texture=texture, item_name="旧名")
        item = user.closet.first()
        resp = client_logged.post(f"/user/closet/{item.id}/name", {"name": "新名"})
        assert resp.json()["code"] == 0
        item.refresh_from_db()
        assert item.item_name == "新名"

    def test_list_payload_matches_static_preview_contract(self, client_logged, user, texture):
        """衣柜 JSON 须带 hash/public，供前端拼伪静态预览 URL（与皮肤库同口径）。

        契约两侧：后端字段 + user_closet.js 的 URL 拼接方式。
        """
        from pathlib import Path as _P

        from textures.models import ClosetItem

        ClosetItem.objects.create(owner=user, texture=texture)
        resp = client_logged.get(
            "/user/closet", headers={"X-Requested-With": "XMLHttpRequest"}
        )
        item = resp.json()["data"][0]
        assert item["hash"] == texture.hash
        assert item["public"] is True

        js = _P("static/js/user_closet.js").read_text(encoding="utf-8")
        # 公开 → 伪静态指纹端点；私密 → 鉴权端点回落
        assert '"-h150.png"' in js
        assert "item.public" in js
        assert '"/preview/" + item.tid + "?height=150"' in js

    def test_remove_from_closet(self, client_logged, user, texture):
        from textures.models import ClosetItem

        item = ClosetItem.objects.create(owner=user, texture=texture)
        resp = client_logged.post(f"/user/closet/{item.id}/remove")
        assert resp.json()["code"] == 0
        assert not ClosetItem.objects.filter(id=item.id).exists()


# ---- 通知 ----


class TestNotifications:
    def test_list(self, client_logged, user):
        Notification.objects.create(recipient=user, title="欢迎", content="哈哈")
        resp = client_logged.get(
            "/user/notifications",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.json()["code"] == 0
        data = resp.json()["data"]
        # 分页响应契约：items + 分页元信息（单页时 has_* 为 False）
        assert len(data["items"]) == 1
        assert data["items"][0]["title"] == "欢迎"
        assert data["page"] == 1
        assert data["num_pages"] == 1
        assert data["has_prev"] is False and data["has_next"] is False

    def test_list_time_localized_and_formatted(self, client_logged, user):
        """时间按 settings.TIME_ZONE 本地化为 Y-m-d H:i（不再 ISO+偏移）。"""
        import datetime as _dt

        from django.test import override_settings

        n = Notification.objects.create(recipient=user, title="t", content="c")
        # 固定 UTC 时刻：2026-11-13 06:30 UTC → 北京 14:30
        n.created_at = _dt.datetime(2026, 11, 13, 6, 30, tzinfo=_dt.UTC)
        n.save(update_fields=["created_at"])
        with override_settings(TIME_ZONE="Asia/Shanghai"):
            resp = client_logged.get(
                "/user/notifications",
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        assert resp.json()["data"]["items"][0]["created_at"] == "2026-11-13 14:30"

    def test_mark_read(self, client_logged, user):
        n = Notification.objects.create(recipient=user, title="t", content="c")
        resp = client_logged.post(f"/user/notifications/{n.id}/read")
        assert resp.json()["code"] == 0
        n.refresh_from_db()
        assert n.read_at is not None

    def test_read_all_only_own_notifications(self, client_logged, user):
        """一键全部已读只作用于本人通知（他人通知不受影响）。"""
        mine_unread = Notification.objects.create(recipient=user, title="m1", content="c")
        mine_read = Notification.objects.create(recipient=user, title="m2", content="c")
        mine_read.read_at = timezone.now()
        mine_read.save()
        other = User.objects.create_user(
            email="other9@x.com", nickname="other9", password="password8"
        )
        other_unread = Notification.objects.create(recipient=other, title="o1", content="c")

        resp = client_logged.post("/user/notifications/read-all")
        assert resp.json()["code"] == 0

        mine_unread.refresh_from_db()
        other_unread.refresh_from_db()
        assert mine_unread.read_at is not None  # 我的未读 → 已读
        assert other_unread.read_at is None  # 他人的绝不动

    def test_read_all_idempotent(self, client_logged, user):
        """重复调用幂等，返回 0 条时也成功。"""
        resp = client_logged.post("/user/notifications/read-all")
        assert resp.json()["code"] == 0
        assert "0 条" in resp.json()["message"]

    def test_read_all_requires_login(self, client):
        assert client.post("/user/notifications/read-all").status_code == 302

    def test_other_users_notification_forbidden(self, client_logged, user):
        other = User.objects.create_user(
            email="n2@x.com", nickname="n2", password="password8"
        )
        n = Notification.objects.create(recipient=other, title="x", content="y")
        resp = client_logged.post(f"/user/notifications/{n.id}/read")
        assert resp.json()["code"] == 1

    def test_delete_own_notification(self, client_logged, user):
        n = Notification.objects.create(recipient=user, title="t", content="c")
        resp = client_logged.post(f"/user/notifications/{n.id}/delete")
        assert resp.json()["code"] == 0
        assert not Notification.objects.filter(id=n.id).exists()

    def test_delete_other_users_notification_rejected(self, client_logged, user):
        other = User.objects.create_user(
            email="n3@x.com", nickname="n3", password="password8"
        )
        n = Notification.objects.create(recipient=other, title="x", content="y")
        resp = client_logged.post(f"/user/notifications/{n.id}/delete")
        assert resp.json()["code"] == 1
        assert Notification.objects.filter(id=n.id).exists()

    def test_delete_get_rejected(self, client_logged, user):
        """删除限定 POST（防 GET 惯用语误删）。"""
        n = Notification.objects.create(recipient=user, title="t")
        assert client_logged.get(
            f"/user/notifications/{n.id}/delete"
        ).status_code == 405
        assert Notification.objects.filter(id=n.id).exists()

    def test_clear_all_only_own(self, client_logged, user):
        Notification.objects.create(recipient=user, title="a")
        Notification.objects.create(recipient=user, title="b")
        other = User.objects.create_user(
            email="n4@x.com", nickname="n4", password="password8"
        )
        kept = Notification.objects.create(recipient=other, title="keep")
        resp = client_logged.post("/user/notifications/clear")
        assert resp.json()["code"] == 0
        assert not Notification.objects.filter(recipient=user).exists()
        assert Notification.objects.filter(id=kept.id).exists()

    def test_clear_all_empty_ok(self, client_logged, user):
        resp = client_logged.post("/user/notifications/clear")
        assert resp.json()["code"] == 0
        assert "0 条" in resp.json()["message"]

    def test_clear_all_requires_login(self, client):
        assert client.post("/user/notifications/clear").status_code == 302

    def test_pagination_20_per_page(self, client_logged, user):
        """25 条通知 → 两页（20 + 5），元信息齐全；不再静默截断。"""
        for i in range(25):
            Notification.objects.create(recipient=user, title=f"n{i}")
        resp = client_logged.get(
            "/user/notifications",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        data = resp.json()["data"]
        assert data["num_pages"] == 2
        assert len(data["items"]) == 20
        assert data["has_next"] is True and data["has_prev"] is False
        # 第一页为最新（按 created_at 倒序，同秒内按主键序）
        titles = {n["title"] for n in data["items"]}
        assert "n24" in titles and "n5" in titles and "n4" not in titles

        resp = client_logged.get(
            "/user/notifications?page=2",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        data = resp.json()["data"]
        assert data["page"] == 2
        assert len(data["items"]) == 5
        assert data["has_prev"] is True and data["has_next"] is False

    def test_pagination_out_of_range_clamped(self, client_logged, user):
        """越界/非法页码钳制而非报错（Django get_page 语义）：
        PageNotAnInteger（"abc"）→ 第一页；EmptyPage（0/负数/超上限）→ 末页。"""
        for i in range(25):
            Notification.objects.create(recipient=user, title=f"n{i}")

        def _page(param):
            resp = client_logged.get(
                f"/user/notifications?page={param}",
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            return resp.json()["data"]

        data = _page("abc")
        assert data["page"] == 1 and data["items"]
        # 0 / 负数 / 超上限 → 末页（get_page EmptyPage 回落语义）
        for bad in ("0", "-3", "99"):
            data = _page(bad)
            assert data["page"] == 2
            assert len(data["items"]) == 5, f"page={bad} 不应返回空"

    def test_page_container_matches_js_selector(self, client_logged, user):
        """UI 契约：通知页容器须与 user_notifications.js 的选择器一致。

        真实事故：BS5 迁移把模板 .bs-card-body 改成 .card-body，
        JS 仍查旧类 → box=null → TypeError 静默失败，页面空白
        （API 层测试全绿拦不住，此测试锁前端两侧一致性）。
        """
        html = client_logged.get("/user/notifications").content.decode()
        assert 'id="notifications-list"' in html
        # 模板容器类
        assert '<div class="card-body"></div>' in html
        # JS 选择器同侧（静态文件级锁定）
        from pathlib import Path as _P

        js = _P("static/js/user_notifications.js").read_text(encoding="utf-8")
        assert '#notifications-list .card-body' in js
        assert ".bs-card-body" not in js  # 旧类选择器不得回流

    def test_notifications_page_sets_csrf_cookie(self, client_logged, user):
        """页面必须种下 csrftoken cookie（页面内 POST 的前置条件）。

        真实事故：通知页无表单，浏览器若无 csrftoken cookie 则
        全部已读/单条已读 POST 一律 403（返回 HTML，前端 JSON 解析
        失败）→ 点击"无反应"。ensure_csrf_cookie 保证 cookie 存在。
        """
        resp = client_logged.get("/user/notifications")
        assert resp.status_code == 200
        assert "csrftoken" in resp.cookies


# ---- 举报 ----


class TestReports:
    def test_submit_report(self, client_logged, user):
        texture = Texture.objects.create(
            name="t", type="steve", hash="c" * 64, size=1,
            uploader=user, public=True,
        )
        resp = client_logged.post("/user/report", {
            "tid": texture.tid, "reason": "含违规内容",
        })
        assert resp.json()["code"] == 0
        report = Report.objects.first()
        assert report.reason == "含违规内容"
        assert report.reporter == user

    def test_report_requires_reason(self, client_logged, user):
        texture = Texture.objects.create(
            name="t", type="steve", hash="d" * 64, size=1,
            uploader=user, public=True,
        )
        resp = client_logged.post("/user/report", {"tid": texture.tid, "reason": ""})
        assert resp.json()["code"] == 1



# ---- 签到（选项驱动，对照原版 sign_score/sign_gap_time/sign_after_zero）----


class TestSign:
    def _set(self, **opts):
        from options.models import Option

        for k, v in opts.items():
            Option.objects.set(k, str(v))

    def _last_sign(self, user, **delta):
        import datetime as dt

        from django.utils import timezone as dj_tz

        user.last_sign_at = dj_tz.now() - dt.timedelta(**delta)
        user.save()

    def test_daily_sign_awards_range_score(self, client_logged, user):
        """积分取 sign_score 范围随机值（确定性用 10,10）。"""
        self._set(sign_score="10,10")
        before = user.score
        self._last_sign(user, days=2)
        resp = client_logged.post("/user/sign")
        assert resp.json()["code"] == 0
        user.refresh_from_db()
        assert user.score == before + 10

    def test_default_gap_24h_blocks_repeat(self, client_logged, user):
        """默认 24 小时冷却：刚签过立即再签被拒。"""
        self._set(sign_score="5,5")
        self._last_sign(user, days=2)
        assert client_logged.post("/user/sign").json()["code"] == 0
        assert client_logged.post("/user/sign").json()["code"] == 1

    def test_gap_elapsed_allows_sign(self, client_logged, user):
        """冷却已过（25 小时前签到）可再签。"""
        self._set(sign_score="5,5", sign_gap_time="24")
        self._last_sign(user, hours=25)
        assert client_logged.post("/user/sign").json()["code"] == 0

    def test_sign_message_includes_award(self, client_logged, user):
        """签到成功提示带本次积分（范围确定性 10,10）。"""
        self._set(sign_score="10,10")
        self._last_sign(user, days=2)
        resp = client_logged.post("/user/sign")
        assert "积分 +10" in resp.json()["message"]

    def test_sign_message_without_award(self, client_logged, user):
        """范围 0,0 时不出现「积分 +0」赘述。"""
        self._set(sign_score="0,0")
        self._last_sign(user, days=2)
        assert client_logged.post("/user/sign").json()["message"] == "签到成功"

    def test_get_sign_rejected(self, client_logged):
        """状态变更限定 POST：GET 不触发签到（防 CSRF 惯用语）。"""
        assert client_logged.get("/user/sign").status_code == 405

    def test_after_zero_daily_reset(self, client_logged, user):
        """零点模式：昨天签过 → 今天可签；今天签过 → 拒绝。"""
        self._set(sign_after_zero="1", sign_score="5,5")
        self._last_sign(user, days=1)
        assert client_logged.post("/user/sign").json()["code"] == 0
        assert client_logged.post("/user/sign").json()["code"] == 1

    def test_after_zero_ignores_gap_hours(self, client_logged, user):
        """零点模式下 sign_gap_time 不生效：昨天签的即使不足 24h 也可签。"""
        self._set(sign_after_zero="1", sign_gap_time="48", sign_score="5,5")
        self._last_sign(user, hours=20)  # 不足 48h，但跨过今天零点
        resp = client_logged.post("/user/sign")
        assert resp.json()["code"] == 0

    def test_response_carries_next_sign_text(self, client_logged, user):
        """签到成功响应带下次可签文案（按钮即时刷新用）。"""
        self._set(sign_score="5,5", sign_gap_time="24")
        self._last_sign(user, days=2)
        resp = client_logged.post("/user/sign")
        text = resp.json()["data"]["next_sign_text"]
        assert text.endswith("小时") or text.endswith("分钟")


class TestSignStateText:
    """_sign_state 剩余时长文案（对照原版 remainingTimeText）。"""

    def _user(self):
        from accounts.models import User as _U

        return _U.objects.create_user(
            email="s@x.com", nickname="s", password="password8"
        )

    def _set(self, **opts):
        from options.models import Option

        for k, v in opts.items():
            Option.objects.set(k, str(v))

    def _last_sign(self, user, **delta):
        import datetime as dt

        from django.utils import timezone as dj_tz

        user.last_sign_at = dj_tz.now() - dt.timedelta(**delta)
        user.save()

    def test_gap_not_elapsed_shows_hours(self):
        from accounts.views import _sign_state

        self._set(sign_gap_time="24")
        u = self._user()
        self._last_sign(u, minutes=30)  # 剩 23.5 小时 → 23 小时
        can, text = _sign_state(u)
        assert can is False
        assert text == "23 小时"

    def test_gap_below_one_hour_shows_minutes(self):
        from accounts.views import _sign_state

        self._set(sign_gap_time="24")
        u = self._user()
        self._last_sign(u, hours=23, minutes=30)  # 剩 30 分钟
        can, text = _sign_state(u)
        assert can is False
        assert text.endswith("分钟")

    def test_gap_elapsed_week(self):
        from accounts.views import _sign_state

        self._set(sign_gap_time="24")
        u = self._user()
        self._last_sign(u, hours=25)
        assert _sign_state(u) == (True, "")

    def test_after_zero_today_signed(self):
        from accounts.views import _sign_state

        self._set(sign_after_zero="1")
        u = self._user()
        self._last_sign(u, minutes=1)
        can, text = _sign_state(u)
        assert can is False
        assert text

    def test_after_zero_after_yesterday(self):
        from accounts.views import _sign_state

        self._set(sign_after_zero="1")
        u = self._user()
        self._last_sign(u, days=1)
        assert _sign_state(u) == (True, "")

    def test_never_signed(self):
        from accounts.views import _sign_state

        u = self._user()
        assert _sign_state(u) == (True, "")

    def test_dashboard_shows_hours_text(self, client_logged, user):
        """仪表盘按钮显示「N 小时后可再签」，不再显示具体时刻。"""
        self._set(sign_gap_time="24")
        self._last_sign(user, minutes=30)
        html = client_logged.get("/user").content.decode()
        assert "已签到 · 23 小时后可再签" in html
        assert "后可再签" in html
