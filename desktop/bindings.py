"""Bind, unbind or enable browser profiles for an organization in Postiz.

The admin routes accept only a platform-operator session (``User.isSuperAdmin``)
and are the only way to create a browser binding. Binding a profile creates one
``integration`` per platform with ``providerIdentifier`` ``browser-<platform>``,
which members then pick in the editor.

Binding is an upsert on ``(organization, provider, profileId)``: repeating it
only renames the binding, a platform omitted from ``--platforms`` is retired,
and its not-yet-started occurrences fail with a revocation reason. Unbinding
retires every channel of the binding at once.

The ``profileId`` must match what the desktop reports through
``POST /session/report``. The admin API does not check it, so a typo binds a
profile that no worker can claim; compare ``cli-service status`` with the
Gateway ``GET /internal/sessions/{sessionId}`` report before binding.

Examples:
 python3 desktop/bindings.py bind --org ORG --profile WINDOW --merchant MID --name "品牌运营"
 python3 desktop/bindings.py bind --org ORG --profile WINDOW --merchant MID --name "品牌运营" \
 --platforms tiktok,instagram
 python3 desktop/bindings.py unbind --org ORG --binding-id BINDING
 python3 desktop/bindings.py enable --org ORG --merchant MID
"""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import sys
from urllib.parse import quote, urlsplit

DEFAULT_URL = "https://postiz.connexup-dev.net"
PLATFORMS = ("tiktok", "instagram", "rednote", "xiaohongshu")
PROVIDERS = ("bitbrowser", "adspower", "local-chrome")
LABELS = {
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "rednote": "Rednote（国际版小红书）",
    "xiaohongshu": "Xiaohongshu（大陆版小红书）",
}


class PostizError(Exception):
    """An admin route answered with a non-2xx status."""

    def __init__(self, message, hint=None):
        super().__init__(message if hint is None else f"{message}\n{hint}")
        self.hint = hint


def hint_for(status, body):
    if status == 401:
        return "会话无效或已过期：重新登录，把响应头 auth 的值写进会话文件。"
    if status == 403 and "Platform operator required" in body:
        return "该路由只接受平台超管（User.isSuperAdmin）；组织管理员角色不够。"
    if status == 403 and "disabled" in body:
        return "组织尚未开通浏览器发布：先运行 enable --merchant <MERCHANT_ID>。"
    if status == 404 and "SSO merchant" in body:
        return "该 merchantId 不是此组织的已激活成员：核对组织 ID 与父应用 merchant_id。"
    if status == 409:
        return "该组织已登记其他商户；一个组织只能绑定一个商户。"
    if status == 400:
        return "参数被拒绝：检查平台是否有重复或不支持的取值，以及 profileId / name 是否为空。"
    return None


class Postiz:
    """Minimal client for the ``/admin/browser-publishing`` routes."""

    def __init__(self, base, session, org, *, dry_run=False, timeout=30):
        address = urlsplit(base)
        if (
            address.scheme not in ("http", "https")
            or not address.hostname
            or address.username
            or address.password
            or address.query
            or address.fragment
            or address.path not in ("", "/")
        ):
            raise ValueError(
                "--url must be an http(s) origin such as https://postiz.connexup-dev.net"
            )
        if not org or any(c.isspace() for c in org):
            raise ValueError("--org must be a single organization ID")
        self.base = base.rstrip("/")
        self.session = session
        self.org = org
        self.dry_run = dry_run
        self.timeout = timeout

    @property
    def admin(self):
        return "/api/admin/browser-publishing/" + quote(self.org, safe="")

    def request(self, method, path, body=None):
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        if self.dry_run:
            print(f"[dry-run] {method} {self.base}{path}", file=sys.stderr)
            if payload is not None:
                print(f"[dry-run] {payload.decode()}", file=sys.stderr)
            return {}
        status, text = self._send(method, path, payload)
        if not 200 <= status < 300:
            raise PostizError(
                f"{method} {path} returned HTTP {status}: {text.strip()[:400]}",
                hint_for(status, text),
            )
        return json.loads(text) if text.strip() else {}

    def _send(self, method, path, payload):
        address = urlsplit(self.base)
        if address.scheme == "http":
            connection = http.client.HTTPConnection(
                address.hostname, address.port, timeout=self.timeout
            )
        else:
            connection = http.client.HTTPSConnection(
                address.hostname,
                address.port or 443,
                timeout=self.timeout,
                context=ssl.create_default_context(),
            )
        headers = {"auth": self.session, "showorg": self.org, "Content-Type": "application/json"}
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8", "replace")
        finally:
            connection.close()


def read_session(path):
    """Return the session token from a file holding the JWT or ``auth: <JWT>``."""
    text = Path(path).expanduser().read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("auth:"):
            return line.split(":", 1)[1].strip()
        return line
    raise ValueError(f"no session token in {path}")


def normalize_platforms(values):
    """Return the canonical platform tuple for names or 1-based menu indices."""
    chosen = []
    for value in values:
        text = value.strip().lower()
        if not text:
            continue
        if text.isdecimal():
            index = int(text)
            if not 1 <= index <= len(PLATFORMS):
                raise ValueError(f"平台序号超出范围：{value}")
            platform = PLATFORMS[index - 1]
        elif text in PLATFORMS:
            platform = text
        else:
            raise ValueError(f"不支持的平台：{value}（可选 {', '.join(PLATFORMS)}）")
        if platform not in chosen:
            chosen.append(platform)
    if not chosen:
        raise ValueError("至少选择一个平台")
    return tuple(p for p in PLATFORMS if p in chosen)


def parse_platforms(text):
    return normalize_platforms(re.split(r"[\s,，、]+", text.strip()))


def choose_platforms(read=input, write=print):
    """Ask for platforms; indices, names and repeats are all accepted."""
    write("选择要绑定的平台（序号或名称，逗号或空格分隔；直接回车取消）：")
    for index, platform in enumerate(PLATFORMS, 1):
        write(f" {index}) {platform:<12} {LABELS[platform]}")
    while True:
        try:
            answer = read("平台 > ")
        except EOFError:
            raise ValueError("没有可读取的输入；用 --platforms 指定平台") from None
        if not answer.strip():
            raise ValueError("已取消：没有选择平台")
        try:
            return parse_platforms(answer)
        except ValueError as exc:
            write(str(exc))


def build_binding(profile, name, provider, platforms):
    profile_id = profile.strip()
    if not profile_id or any(c.isspace() for c in profile_id):
        raise ValueError("--profile must be a non-empty profile ID without whitespace")
    binding_name = name.strip()
    if not binding_name:
        raise ValueError("--name must not be empty; it prefixes every channel name")
    if provider not in PROVIDERS:
        raise ValueError(f"--provider must be one of {', '.join(PROVIDERS)}")
    return {
        "provider": provider,
        "profileId": profile_id,
        "name": binding_name,
        "platforms": list(normalize_platforms(platforms)),
    }


def set_enabled(client, merchant, enabled, write=print):
    merchant_id = merchant.strip()
    if not merchant_id or any(c.isspace() for c in merchant_id):
        raise ValueError("--merchant must be a non-empty merchant ID without whitespace")
    record = client.request("PUT", client.admin, {"merchantId": merchant_id, "enabled": enabled})
    if client.dry_run:
        return None
    if record.get("merchantId") != merchant_id or record.get("enabled") is not enabled:
        raise ValueError(
            "the service returned a merchant record that does not match the request: "
            + json.dumps(record, ensure_ascii=False)
        )
    write(
        f"{'已开通' if enabled else '已停用'}商户 {merchant_id}"
        f"（组织 {record.get('organizationId')}）"
    )
    if not enabled:
        write("该组织下尚未开始上传的浏览器期次会以撤权原因失败；已开始上传的期次继续。")
    return record


def bind(client, profile, name, provider, platforms, *, enable_org=False, merchant=None, write=print):
    body = build_binding(profile, name, provider, platforms)
    if enable_org:
        if not merchant:
            raise ValueError("--enable-org needs --merchant")
        set_enabled(client, merchant, True, write=write)
    binding = client.request("PUT", client.admin + "/bindings", body)
    if client.dry_run:
        return None
    if (not binding.get("active") or binding.get("organizationId") != client.org
            or binding.get("provider") != body["provider"] or binding.get("profileId") != body["profileId"]):
        raise ValueError("the binding does not match the requested organization, provider and profile")
    binding_id = binding.get("id")
    channels = {
        row.get("providerIdentifier"): row.get("id") for row in binding.get("channels") or []
    }
    missing = ["browser-" + p for p in body["platforms"] if "browser-" + p not in channels]
    if not binding_id or missing:
        raise ValueError(
            "the service returned no binding id or no channel for "
            + ", ".join(missing or ["<binding>"])
        )
    write(
        f"已绑定 {body['provider']}窗口 {body['profileId']}"
        f"（组织 {binding.get('organizationId')}）"
    )
    write(f"BINDING_ID={binding_id}")
    for platform in body["platforms"]:
        write(f"CHANNEL[{platform}]={channels['browser-' + platform]}")
    if body["provider"] == "local-chrome":
        write(
            "注意：本地 Chrome 渠道要求服务端 BROWSER_PUBLISHING_DEV_TEST_TARGETS=true，"
            "且桌面 SAU_DEV_CHROME_ALIASES 含这个别名。"
        )
    write("把 BINDING_ID 记进开通记录；解绑和改名都要用它。")
    return binding


def unbind(client, binding_id, write=print):
    wanted = binding_id.strip()
    if not wanted:
        raise ValueError("--binding-id must not be empty")
    result = client.request("DELETE", client.admin + "/bindings/" + quote(wanted, safe=""))
    if client.dry_run:
        return None
    if result.get("active") is not False or result.get("id") != wanted:
        raise ValueError(
            "the service did not report an inactive binding: "
            + json.dumps(result, ensure_ascii=False)
        )
    write(f"已解绑 {wanted}：该绑定的所有渠道已停用。")
    write("尚未开始上传的期次将以撤权原因失败；已开始上传的期次继续，按原 workflowId 核对回执。")
    return result


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=DEFAULT_URL, help=f"Postiz origin (default: {DEFAULT_URL})")
    common.add_argument("--org", required=True, help="organization ID to operate on")
    common.add_argument(
        "--session-file",
        default=None,
        help="file holding the operator JWT or 'auth: <JWT>' (default: $POSTIZ_SESSION_FILE)",
    )
    common.add_argument(
        "--dry-run", action="store_true", help="print the requests instead of sending them"
    )

    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    bind_command = commands.add_parser(
        "bind", parents=[common], help="create or update a browser profile binding"
    )
    bind_command.add_argument(
        "--profile", required=True, help="provider profile ID the desktop reports"
    )
    bind_command.add_argument("--merchant", required=True, help="parent-app SSO merchant ID")
    bind_command.add_argument(
        "--name", required=True, help="binding name; prefixes every channel name"
    )
    bind_command.add_argument("--provider", default="bitbrowser", choices=PROVIDERS)
    bind_command.add_argument(
        "--platforms",
        default=None,
        help="comma-separated platforms or menu indices (prompts when omitted)",
    )
    bind_command.add_argument(
        "--enable-org",
        action="store_true",
        help="enable browser publishing for the merchant before binding",
    )

    unbind_command = commands.add_parser(
        "unbind", parents=[common], help="retire every channel of a binding"
    )
    unbind_command.add_argument("--binding-id", required=True, help="binding ID printed by bind")

    for name, text in (
        ("enable", "enable browser publishing for a merchant"),
        ("disable", "disable browser publishing for a merchant"),
    ):
        command = commands.add_parser(name, parents=[common], help=text)
        command.add_argument("--merchant", required=True, help="parent-app SSO merchant ID")

    return parser


def session_token(args):
    if args.session_file:
        return read_session(args.session_file)
    path = os.environ.get("POSTIZ_SESSION_FILE")
    if path:
        return read_session(path)
    token = os.environ.get("POSTIZ_SESSION", "").strip()
    if token:
        return token
    raise ValueError(
        "set --session-file, POSTIZ_SESSION_FILE or POSTIZ_SESSION to an operator session"
    )


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        client = Postiz(args.url, session_token(args), args.org, dry_run=args.dry_run)
        if args.command == "bind":
            if args.platforms:
                platforms = parse_platforms(args.platforms)
            elif sys.stdin.isatty():
                platforms = choose_platforms()
            else:
                raise ValueError("no --platforms given and standard input is not a terminal")
            bind(
                client,
                args.profile,
                args.name,
                args.provider,
                platforms,
                enable_org=args.enable_org,
                merchant=args.merchant,
            )
        elif args.command == "unbind":
            unbind(client, args.binding_id)
        else:
            set_enabled(client, args.merchant, args.command == "enable")
    except (OSError, ValueError, PostizError, http.client.HTTPException) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
