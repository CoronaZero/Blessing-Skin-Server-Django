"""accounts 视图：登录/注册/找回/重置/邮箱验证。

对照 PHP 原版 AuthController 全部登录语义，含三项安全修复：
① 账号枚举防护（option login_enumeration_protection，默认关保持原版行为）
② 找回密码响应与是否已发送一致（防枚举）
③ 重置链接一次性（PasswordReset 令牌模型）
"""

import hashlib
from datetime import UTC
from functools import wraps

from django.contrib.auth import authenticate
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from config.clientip import get_client_ip
from config.jsonapi import FAILURE, SPECIAL, SUCCESS, json_response
from options.models import Option

from .captcha import get_captcha_requirements, verify_captcha
from .login_guard import clear as _clear_login_fails
from .login_guard import is_locked as _login_locked
from .login_guard import record_failure as _record_login_fail
from .mailer import send_templated_mail
from .models import PasswordReset, User


def _msa_login_enabled() -> bool:
    """Microsoft 登录入口是否展示（oauth_bridge 未配置时零开销回落 False）。"""
    from oauth_bridge import options as msa_options

    return msa_options.msa_login_ready()


# ---- 登录 ----


def _safe_next(candidate: str) -> bool:
    """仅放行站内相对路径（绝对地址/协议相对地址一律拒绝）。"""
    from django.utils.http import url_has_allowed_host_and_scheme

    return url_has_allowed_host_and_scheme(candidate, allowed_hosts=None)


def guest_only(view):
    """已登录用户访问 guest 页（登录/注册）重定向到用户中心。

    对照原版 guest middleware（RedirectIfAuthenticated：
    Auth::check() ? redirect('user')）——登录/注册四路由原版均套
    guest 组，移植时遗漏。GET 走 302；POST（两表单均为 AJAX bsPost）
    返回带 redirectTo 的 JSON，与登录成功响应形态一致，前端自然跳转。
    尊重安全校验后的 next；forgot/reset 不在原版 guest 组，不拦。
    """
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return view(request, *args, **kwargs)
        next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
        target = next_url if (next_url and _safe_next(next_url)) else "/user"
        if request.method == "POST":
            return json_response("已登录，无需重复操作", SUCCESS, {"redirectTo": target})
        from django.shortcuts import redirect as _redirect

        return _redirect(target)

    return wrapper


@guest_only
@require_GET
def login_page(request):
    """登录页（Tailwind 风格）；受保护页跳转来时回显安全校验后的 next。"""
    next_url = request.GET.get("next", "")
    if next_url and not _safe_next(next_url):
        next_url = ""  # 外站 next 不回显（防 open redirect 钓鱼）
    return render(
        request,
        "accounts/login.html",
        {
            "captcha": get_captcha_requirements(),
            "site_name": Option.objects.get_value("site_name"),
            "next_url": next_url,
            "msa_login_enabled": _msa_login_enabled(),
        },
    )


@guest_only
@require_POST
def login_submit(request):
    identification = request.POST.get("identification", "").strip()
    password = request.POST.get("password", "")

    if not identification or not password:
        return json_response("请填写邮箱/角色名与密码")

    ip = get_client_ip(request)

    # 未配置验证码 provider 时的硬锁定：IP 失败达阈值后 1 小时内拒绝
    # （provider 启用时由验证码承担人机校验，保持原版 >3 次强制的语义）
    if _login_locked(ip):
        return json_response("登录失败次数过多，请 1 小时后再试", SPECIAL)

    # 验证码 provider 启用时无条件强制（verify_captcha 在关闭时返回 True，
    # 不影响无验证码站点；此前仅 fails>3 才校验，启用了 widget 却可绕过）
    if not verify_captcha(request.POST.get("captcha"), ip=ip):
        return json_response("请完成人机验证")

    enum_flag = Option.objects.get_value("login_enumeration_protection") or ""
    enumeration_protected = enum_flag.lower() in ("1", "on", "true")

    user = authenticate(request, username=identification, password=password)
    if user is None:
        # 统一文案：开启枚举防护后不区分“用户不存在/密码错误”
        message = "账号或密码错误"
        code = FAILURE
        if not enumeration_protected:
            exists = _user_exists(identification)
            message = "该账号不存在" if not exists else "密码错误"
            code = SPECIAL if not exists else FAILURE
        _record_login_fail(ip)
        return json_response(message, code)

    if user.permission == User.Permission.BANNED:
        return json_response("账号已被封禁")

    auth_login(request, user)
    _clear_login_fails(ip)
    # 回跳优先级：安全校验后的 next > 会话记录 > 默认用户中心
    next_target = request.POST.get("next") or request.session.pop(
        "last_requested_path", ""
    )
    redirect_to = next_target if (next_target and _safe_next(next_target)) else "/user"
    return json_response("登录成功", SUCCESS, {"redirectTo": redirect_to})


def _user_exists(identification: str) -> bool:
    from players.models import Player

    if "@" in identification:
        return User.objects.filter(email=identification).exists()
    return Player.objects.filter(name=identification).exists()


def _valid_email(email: str) -> bool:
    """邮箱格式校验：EmailField 的校验器在裸 save 不生效，此前仅查含 @。"""
    from django.core.exceptions import ValidationError
    from django.core.validators import EmailValidator

    if not email or len(email) > 100:  # 模型列上限
        return False
    try:
        EmailValidator()(email)
    except ValidationError:
        return False
    return True


# ---- 注册 ----


@guest_only
@require_GET
def register_page(request):
    return render(
        request,
        "accounts/register.html",
        {
            "captcha": get_captcha_requirements(),
            "site_name": Option.objects.get_value("site_name"),
            "invitation_required": (
                Option.objects.get_value("invitation_required") or "0"
            )
            in ("1", "true"),
            # 邀请链接 ?invite=<code> 预填（面板邀请码页一键复制）
            "invite_code": (request.GET.get("invite") or "").strip()[:32],
            "msa_register_enabled": (
                _msa_login_enabled()
                and (Option.objects.get_value("microsoft_register_enabled") or "0")
                .strip().lower() in ("1", "true", "on")
            ),
        },
    )


@guest_only
@require_POST
def register_submit(request):
    # disable-registration 内嵌能力
    if (Option.objects.get_value("disable_registration") or "0") in ("1", "true"):
        return json_response("本站已关闭注册")

    if not verify_captcha(request.POST.get("captcha"), ip=get_client_ip(request)):
        return json_response("人机验证未通过")

    email = request.POST.get("email", "").strip()
    password = request.POST.get("password", "")
    nickname = (request.POST.get("nickname") or "").strip()

    if not _valid_email(email):
        return json_response("请填写有效邮箱")
    if len(password) < 8 or len(password) > 32:
        return json_response("密码长度需为 8-32 位")
    if User.objects.filter(email=email).exists():
        return json_response("该邮箱已被注册")
    if not nickname:
        nickname = email.split("@")[0]

    # 邀请码内嵌能力
    invitation_required = (Option.objects.get_value("invitation_required") or "0") in ("1", "true")
    invitation = None
    if invitation_required:
        from invitation.models import InvitationCode

        code_value = (request.POST.get("invitation_code") or "").strip()
        invitation = InvitationCode.objects.filter(
            code=code_value, used_by__isnull=True
        ).first()
        if invitation is None:
            return json_response("邀请码无效或已被使用")

    # regs_per_ip：同 IP 注册数上限（对照原版）
    ip = get_client_ip(request)
    try:
        regs_limit = int(Option.objects.get_value("regs_per_ip") or 3)
    except ValueError:
        regs_limit = 3
    if User.objects.filter(ip=ip).count() >= regs_limit:
        return json_response(f"该 IP 注册数已达上限（{regs_limit}）")

    user = User.objects.create_user(
        email=email, nickname=nickname, password=password, ip=ip
    )
    # 新用户初始积分（对照原版 user_initial_score；此前未发放）
    try:
        initial_score = int(Option.objects.get_value("user_initial_score") or 0)
    except ValueError:
        initial_score = 0
    if initial_score > 0:
        user.score = initial_score
        user.save(update_fields=["score"])

    if invitation is not None:
        from django.utils import timezone

        invitation.used_by = user
        invitation.used_at = timezone.now()
        invitation.save(update_fields=["used_by", "used_at"])

    if (Option.objects.get_value("require_verification") or "0") in ("1", "true"):
        _send_verification_mail(user)

    auth_login(request, user)
    return json_response("注册成功", SUCCESS, {"redirectTo": "/user"})


# ---- 登出 ----


@require_POST
def logout_submit(request):
    if not request.user.is_authenticated:
        return json_response("尚未登录", FAILURE)
    auth_logout(request)
    return json_response("已退出登录", SUCCESS)


# ---- 找回密码 / 重置 ----


@require_GET
def forgot_page(request):
    # 后端要求验证码（handleForgot），页面必须渲染 widget，否则死锁
    return render(
        request,
        "accounts/forgot.html",
        {
            "captcha": get_captcha_requirements(),
            "site_name": Option.objects.get_value("site_name"),
        },
    )


@require_POST
def forgot_submit(request):
    email = request.POST.get("email", "").strip()
    if not email or "@" not in email:
        return json_response("请填写有效邮箱")

    if not verify_captcha(request.POST.get("captcha"), ip=get_client_ip(request)):
        return json_response("人机验证未通过")

    # IP 限速 180s（对照原版 last_mail）
    ip = get_client_ip(request)
    mail_key = "last_mail:" + hashlib.sha256(ip.encode()).hexdigest()
    if cache.get(mail_key) is not None:
        return json_response("邮件发送过于频繁，请稍后再试", SPECIAL)

    user = User.objects.filter(email=email).first()
    if user is not None:
        if not cache.add(mail_key, 1, 180):
            return json_response("邮件发送过于频繁，请稍后再试", SPECIAL)
        try:
            reset = PasswordReset.issue(user)
            site_name = Option.objects.get_value("site_name") or "Blessing Skin"
            link = f"{_base_url(request)}{reverse('accounts:reset_page')}"
            link = f"{link}?uid={user.uid}&token={reset.token}"
            send_templated_mail(
                template_name="mail/reset_password.html",
                subject_prefix=f"【{site_name}】重置你的密码",
                recipient_list=[email],
                context={"link": link},
            )
        except Exception:
            # 发送失败允许立即重试；只有成功取得冷却标记的请求会进入这里。
            cache.delete(mail_key)
            raise

    # 防枚举：无论邮箱是否存在，响应一致
    return json_response("如果该邮箱已注册，重置邮件已发送", SUCCESS)


@require_GET
def reset_page(request):
    return render(
        request,
        "accounts/reset.html",
        {"uid": request.GET.get("uid", ""), "token": request.GET.get("token", "")},
    )


@require_POST
def reset_submit(request):
    # token/uid 允许来自 URL query（邮件链接直 POST）或表单体
    uid = request.POST.get("uid") or request.GET.get("uid", "")
    token = request.POST.get("token") or request.GET.get("token", "")
    password = request.POST.get("password", "")
    confirm = request.POST.get("password_confirmation", "")

    try:
        user = User.objects.get(uid=int(uid)) if uid else None
    except (ValueError, User.DoesNotExist):
        user = None
    if user is None:
        return json_response("重置链接无效")

    if len(password) < 8 or len(password) > 32:
        return json_response("密码长度需为 8-32 位")
    if confirm and password != confirm:
        return json_response("两次输入的密码不一致")
    if token.startswith("Bearer "):
        token = token[7:]

    if not PasswordReset.consume(user, token):
        return json_response("重置链接无效或已失效")

    user.set_password(password)
    user.save(update_fields=["password"])
    from yggdrasil.tokens import revoke_all_tokens

    revoke_all_tokens(user)
    # 密码重置后吊销当前会话（安全修复：改密后全端下线）
    request.session.flush()
    return json_response("密码已重置", SUCCESS)


# ---- 邮箱验证 ----


def _send_verification_mail(user):
    from .verification import make_verification_link

    link = make_verification_link(user)
    site_name = Option.objects.get_value("site_name") or "Blessing Skin"
    send_templated_mail(
        template_name="mail/verify_email.html",
        subject_prefix=f"【{site_name}】验证你的邮箱",
        recipient_list=[user.email],
        context={"link": link},
    )


def verify_email(request, token):
    from .verification import resolve_verification_token

    user = resolve_verification_token(token)
    if user is None:
        return render(request, "accounts/verify.html", {"ok": False})
    user.verified = True
    user.save(update_fields=["verified"])
    return render(request, "accounts/verify.html", {"ok": True})


def _base_url(request) -> str:
    scheme = "https" if request.is_secure() else "http"
    return f"{scheme}://{request.get_host()}"


def _bs_user_json(user):
    """用户概要 JSON（模板注入 BS_USER 全局，纯辅助函数非视图）。"""
    import json as _json

    payload = _json.dumps(
        {
            "nickname": user.nickname,
            "email": user.email,
            "score": user.score,
            "players": [
                {"pid": p.pid, "name": p.name, "uuid": p.uuid}
                for p in user.players.all()
            ],
        },
        ensure_ascii=False,
    )
    # <script> 上下文安全转义：HTML 解析器不认 JS 字符串边界，
    # json.dumps 不转义 < > &，值中携带 </script> 即逃逸脚本块。
    # \u003c 为合法 JSON 转义，JS 解析结果不变，模板与前端零改动。
    return (
        payload.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


@login_required
def user_dashboard(request):
    """用户中心仪表盘（分页改造后的主页：概览+签到+最近通知）。"""

    recent_notifications = (
        request.user.notifications.order_by("-created_at")[:5]
    )
    # 公告渲染 Markdown（仅超管可写，可信边界内）
    # 仪表盘只显示 <!--more--> 截断前的内容；独立页显示全文
    import markdown as _md

    announcement_raw = Option.objects.get_value("site_announcement") or ""
    raw_upper = announcement_raw.split("<!--more-->")[0]
    announcement = _md.markdown(raw_upper) if raw_upper else ""
    has_more = "<!--more-->" in announcement_raw

    # 签到状态（选项驱动，与 daily_sign 同一套判定）
    can_sign, next_sign_text = _sign_state(request.user)

    # 快速配置启动器卡片（对照原版 yggdrasil-api 插件 dnd 板块；
    # 文案选项化——原版硬编码在 lang 文件中不可改）
    ygg_dnd = None
    if (Option.objects.get_value("ygg_show_config_section") or "0") in (
        "1", "true", "on",
    ):
        from yggdrasil.views import _public_base_url

        base = _public_base_url(request)
        ygg_dnd = {
            "api_url": f"{base}/api/yggdrasil/",
            "title": (Option.objects.get_value("ygg_dnd_title") or "").strip()
            or "快速配置启动器",
            "tip": (Option.objects.get_value("ygg_dnd_tip") or "").strip()
            or "点击下方按钮复制 API 地址，或将按钮拖动至启动器的任意界面"
              "即可快速添加认证服务器。",
            "button": (Option.objects.get_value("ygg_dnd_button") or "").strip()
            or "将此按钮拖动至启动器",
        }
    return render(
        request,
        "accounts/dashboard.html",
        {
            "site_name": Option.objects.get_value("site_name"),
            "bs_user_json": _bs_user_json(request.user),
            "recent_notifications": recent_notifications,
            "announcement": announcement,
            "announcement_raw": announcement_raw,
            "has_more": has_more,
            "can_sign": can_sign,
            "next_sign_text": next_sign_text,
            "ygg_dnd": ygg_dnd,
        },
    )


@login_required
def profile_view(request):
    """资料页（分页改造后专指资料设置）/ POST 修改资料。

    匿名 GET 此前会因 _bs_user_json(AnonymousUser) 抛 AttributeError 500，
    补登录保护与站内其余用户中心页一致。
    """
    if request.method == "POST":
        return profile_submit(request)
    from oauth_bridge.models import MsaIdentity

    identity = MsaIdentity.objects.filter(user=request.user).first()
    return render(
        request,
        "accounts/profile.html",
        {
            "site_name": Option.objects.get_value("site_name"),
            "bs_user_json": _bs_user_json(request.user),
            "msa_identity": identity,
            "msa_login_enabled": _msa_login_enabled(),
        },
    )


# ---- 用户中心：资料 / 通知 / 签到 ----


@login_required
@require_POST
def profile_submit(request):
    """修改资料（对照原版 handleProfile action 分派）。"""
    action = request.POST.get("action", "")
    user = request.user

    if action == "nickname":
        nickname = (request.POST.get("new_nickname") or "").strip()
        if not nickname or len(nickname) > 32:
            return json_response("昵称长度须为 1-32 个字符")
        user.nickname = nickname
        user.save(update_fields=["nickname"])
        return json_response("昵称已更新", SUCCESS)

    if action == "password":
        current = request.POST.get("current_password", "")
        new = request.POST.get("new_password", "")
        if not user.verify_password(current):
            return json_response("当前密码错误")
        if len(new) < 8 or len(new) > 32:
            return json_response("新密码长度须为 8-32 位")
        user.set_password(new)
        user.save(update_fields=["password"])
        # 吊销全部登录会话之外的本会话继续有效（Django 语义：保持本会话）
        from django.contrib.auth import update_session_auth_hash

        update_session_auth_hash(request, user)
        # Yggdrasil 令牌全撤销（对照原版改密吊销语义）
        from yggdrasil.tokens import revoke_all_tokens

        revoke_all_tokens(user)

        from notifications.services import notify

        notify(
            user, "密码已修改",
            "你的账号密码刚刚被修改，全部登录令牌已失效。如非本人操作，"
            "请立即通过「忘记密码」重置并联系管理员。",
        )
        return json_response("密码已更新", SUCCESS)

    if action == "email":
        email = (request.POST.get("email") or "").strip()
        password = request.POST.get("password", "")
        if not _valid_email(email):
            return json_response("邮箱格式不正确")
        from accounts.models import User

        if User.objects.filter(email=email).exists():
            return json_response("该邮箱已被使用")
        if not user.verify_password(password):
            return json_response("密码错误")
        user.email = email
        user.verified = False
        user.save(update_fields=["email", "verified"])
        return json_response("邮箱已更新，请重新验证", SUCCESS)

    if action == "delete":
        if user.is_admin():
            return json_response("管理员账号不能删除")
        if not user.verify_password(request.POST.get("password", "")):
            return json_response("密码错误")
        # 对照原版：删除级联（players 由 FK CASCADE 处理）
        auth_logout(request)
        user.delete()
        return json_response("账号已注销", SUCCESS)

    if action == "avatar":
        return avatar_submit(request)

    return json_response("未知的操作")


@login_required
@require_POST
def avatar_submit(request):
    """设置/清除自定义头像（set=皮肤纹理 TID / clear）。

    PHP 原版 users.avatar 字段此前从未被使用，本次接通：
    仅接受皮肤类纹理（steve/alex），头像渲染取其面部。
    """
    user = request.user
    sub = (request.POST.get("sub") or "").strip()
    if sub == "clear":
        user.avatar = 0
        user.save(update_fields=["avatar"])
        return json_response("已恢复默认头像（角色皮肤）", SUCCESS)
    if sub != "set":
        return json_response("未知的操作")

    from textures.models import Texture

    try:
        tid = int(request.POST.get("tid") or 0)
    except ValueError:
        return json_response("参数无效")
    texture = Texture.objects.filter(tid=tid).first()
    if texture is None:
        return json_response("纹理不存在")
    # 权限：公开或本人上传（私密纹理不开放做他人头像）
    if not texture.public and texture.uploader_id != user.uid:
        return json_response("无权使用该纹理")
    if texture.type not in ("steve", "alex"):
        return json_response("仅皮肤类型可设为头像")
    user.avatar = texture.tid
    user.save(update_fields=["avatar"])
    return json_response("已设为头像", SUCCESS)


@login_required
@require_GET
@ensure_csrf_cookie
def notifications_list(request):
    """三协商：浏览器直达=通知页 / AJAX=JSON（分页，每页 20 条）。

    ensure_csrf_cookie：通知页无表单，必须显式保证 csrftoken cookie
    存在，否则页面内的 POST（单条/全部已读）会 403 静默失败。
    """
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return render(
            request,
            "users/notifications.html",
            {"site_name": Option.objects.get_value("site_name")},
        )

    from django.core.paginator import Paginator

    try:
        page_no = int(request.GET.get("page") or 1)
    except ValueError:
        page_no = 1
    # get_page 自动钳制越界页码（0/负数/超上限回落末页）；
    # -id 为第二排序键：同 created_at（同秒批量产生）时保持稳定倒序
    page = Paginator(
        request.user.notifications.all().order_by("-created_at", "-id"), 20
    ).get_page(page_no)
    items = [
        {
            "id": n.id,
            "title": n.title,
            "content": n.content,
            "read": n.read_at is not None,
            # 显示层格式化：按 settings.TIME_ZONE 本地化（.env 可配），
            # 前端直接渲染字符串，不再显示带 +00:00 偏移的原始 ISO 串
            "created_at": timezone.localtime(n.created_at).strftime(
                "%Y-%m-%d %H:%M"
            ),
        }
        for n in page.object_list
    ]
    return json_response("", SUCCESS, {
        "items": items,
        "page": page.number,
        "num_pages": page.paginator.num_pages,
        "has_prev": page.has_previous(),
        "has_next": page.has_next(),
    })


@login_required
@require_POST
def notification_read(request, notification_id: int):

    n = request.user.notifications.filter(id=notification_id).first()
    if n is None:
        return json_response("通知不存在")
    n.mark_as_read()
    return json_response("已标记已读", SUCCESS)


@login_required
@require_POST
def notification_read_all(request):
    """一键全部已读（严格限定本人通知范围，幂等）。"""
    from django.utils import timezone

    updated = request.user.notifications.filter(read_at__isnull=True).update(
        read_at=timezone.now()
    )
    return json_response(f"已将 {updated} 条通知标记为已读", SUCCESS)


@login_required
@require_POST
def notification_delete(request, notification_id: int):
    """删除单条通知（严格限定本人范围）。"""
    n = request.user.notifications.filter(id=notification_id).first()
    if n is None:
        return json_response("通知不存在")
    n.delete()
    return json_response("已删除该通知", SUCCESS)


@login_required
@require_POST
def notification_clear(request):
    """清空本人全部通知。"""
    deleted, _ = request.user.notifications.all().delete()
    return json_response(f"已清空 {deleted} 条通知", SUCCESS)


@login_required
@require_GET
def announcement_page(request):
    """独立公告页（管理员 Markdown，全站可读）。"""
    import markdown as _md

    raw = Option.objects.get_value("site_announcement") or ""
    announcement = _md.markdown(raw) if raw else ""
    return render(
        request,
        "users/announcement.html",
        {
            "site_name": Option.objects.get_value("site_name"),
            "announcement": announcement,
        },
    )


@login_required
@require_POST
def resend_verification(request):
    """重发邮箱验证邮件（每用户 60s 冷却）。"""
    user = request.user
    if user.verified:
        return json_response("邮箱已验证，无需重发")
    cooldown_key = "resend_vf:" + str(user.uid)
    if cache.get(cooldown_key):
        return json_response("发送过于频繁，请 1 分钟后再试")
    if not cache.add(cooldown_key, 1, 60):
        return json_response("发送过于频繁，请 1 分钟后再试")
    try:
        _send_verification_mail(user)
    except Exception:
        cache.delete(cooldown_key)
        raise
    return json_response("验证邮件已发送，请查收（含垃圾箱）", SUCCESS)


def _sign_options() -> tuple[bool, int, int, int]:
    """签到选项 (after_zero, gap_hours, score_min, score_max)。

    对照 PHP 原版 config/options.php 默认值：sign_after_zero=false、
    sign_gap_time=24、sign_score="10,100"。
    """
    after_zero = (Option.objects.get_value("sign_after_zero") or "false").strip().lower() in (
        "1", "true", "on",
    )
    try:
        gap_hours = int(Option.objects.get_value("sign_gap_time") or 24)
    except ValueError:
        gap_hours = 24
    raw = (Option.objects.get_value("sign_score") or "10,100").strip()
    try:
        lo_s, hi_s = raw.split(",", 1)
        score_min, score_max = int(lo_s), int(hi_s)
    except ValueError:
        score_min, score_max = 10, 100
    if score_max < score_min:
        score_min, score_max = score_max, score_min
    return after_zero, gap_hours, score_min, score_max


def _sign_state(user) -> tuple[bool, str]:
    """签到状态 (可签?, 下次可签剩余文案)。

    对照原版 UserController::sign 的 remainingTime 与前端 scoreUtils：
    - sign_after_zero：今天（站点时区）已签 → 明天 00:00 后可签；
      上次签到早于今天零点 → 可签
    - 否则：last_sign + sign_gap_time 小时后可签
    文案：剩余 <60 分钟 →「N 分钟」，否则「N 小时」（截断取整）。
    库内恒存 UTC——零点按 settings.TIME_ZONE 本地化后换算回 UTC 比较。
    """
    from datetime import timedelta

    after_zero, gap_hours, _lo, _hi = _sign_options()
    now = timezone.now()
    last = user.last_sign_at
    if after_zero:
        local_now = timezone.localtime(now)
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = day_start.astimezone(UTC)
        if last is None or last < cutoff:
            return True, ""
        next_sign = day_start + timedelta(days=1)
    else:
        if last is None or last + timedelta(hours=gap_hours) <= now:
            return True, ""
        next_sign = last + timedelta(hours=gap_hours)
    remaining = (next_sign - now).total_seconds()
    if remaining < 3600:
        return False, f"{max(0, int(remaining // 60))} 分钟"
    return False, f"{int(remaining // 3600)} 小时"


@login_required
@require_POST
def daily_sign(request):
    """每日签到（对照原版 UserController::sign：选项驱动冷却 + 范围随机积分）。

    - sign_after_zero=true：每日当地时间 00:00 重置（今天已签 → 明天零点）
    - 否则 last_sign + sign_gap_time 小时后可再签（PHP 默认 24 小时）
    - 积分 = rand(sign_score 范围，PHP 默认 10,100)

    冷却校验 + 计分 + 记录时间以单条条件 UPDATE 原子完成：读-改-写
    模式下并发双请求可重复加分；状态变更同时限定 POST（GET 不触发）。
    """
    import random
    from datetime import timedelta

    from django.db.models import F, Q

    user = request.user
    now = timezone.now()
    after_zero, gap_hours, score_min, score_max = _sign_options()

    if after_zero:
        local_now = timezone.localtime(now)
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = day_start.astimezone(UTC)
        can_filter = Q(last_sign_at__isnull=True) | Q(last_sign_at__lt=cutoff)
    else:
        can_filter = Q(last_sign_at__isnull=True) | Q(
            last_sign_at__lte=now - timedelta(hours=gap_hours)
        )

    award = random.randint(score_min, score_max)
    updated = User.objects.filter(uid=user.uid).filter(can_filter).update(
        score=F("score") + award,
        last_sign_at=now,
    )
    if not updated:
        return json_response("今天已经签到过了")
    user.refresh_from_db()
    _, next_text = _sign_state(user)
    message = f"签到成功，积分 +{award}" if award else "签到成功"
    return json_response(
        message, SUCCESS, {"score": user.score, "next_sign_text": next_text}
    )
