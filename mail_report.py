"""Send a local Chinese literature report through authenticated SMTP over TLS."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import hashlib
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent
DEFAULT_PASSWORD_ENV = "PLANTEV_SMTP_PASSWORD"
BODY_LIMIT = 6500
ADDRESS_PATTERN = re.compile(r"[^\s<>;,]+@[^\s<>;,]+")
LINK_PATTERN = re.compile(r"\[([^\]\n]+)\]\(<?(https?://[^\s>\n]+?)>?\)")
MECHANISM_IMAGE = re.compile(
    r"(?m)^[ ]{0,3}!\[(机制图|研究证据图|证据概览)\]\((mechanisms/paper-[1-5]\.png)\)$"
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class UnconfiguredSMTP(RuntimeError):
    """An SMTP credential has not yet been supplied."""


class DeliveryError(RuntimeError):
    """An SMTP connection or delivery did not complete successfully."""


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    security: str
    username: str
    from_address: str
    to_address: str
    password_env: str


def read_config(path: Path) -> MailConfig:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("邮件配置须为 JSON 对象")
    unexpected_credentials = {"password", "smtp_password", "token", "credential_file"} & raw.keys()
    if unexpected_credentials:
        raise ValueError("请通过环境变量提供 SMTP 授权码，并从邮件配置中移除凭据字段")

    def field(name: str, default: str = "") -> str:
        value = raw.get(name, default)
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ValueError(f"邮件配置中的 {name} 缺失或格式有误")
        return value.strip()

    host = field("host")
    if re.fullmatch(r"[A-Za-z0-9.-]+", host) is None:
        raise ValueError("邮件配置中的 host 须为 SMTP 主机名")
    security = field("security", "ssl")
    if security not in {"ssl", "starttls"}:
        raise ValueError("邮件配置中的 security 须为 ssl 或 starttls")
    port = raw.get("port", 465 if security == "ssl" else 587)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("邮件配置中的 port 须为有效端口")
    username = field("username")
    from_address = field("from_address", username)
    to_address = field("to_address")
    for label, address in (("from_address", from_address), ("to_address", to_address)):
        if not address.isascii() or not ADDRESS_PATTERN.fullmatch(address):
            raise ValueError(f"邮件配置中的 {label} 须为单个邮件地址")
        try:
            Address(addr_spec=address)
        except (ValueError, HeaderParseError) as error:
            raise ValueError(f"邮件配置中的 {label} 格式有误") from error
    password_env = field("password_env", DEFAULT_PASSWORD_ENV)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", password_env):
        raise ValueError("邮件配置中的 password_env 须为环境变量名称")
    return MailConfig(host, port, security, username, from_address, to_address, password_env)


def smtp_password(config: MailConfig) -> str:
    password = os.environ.get(config.password_env, "")
    if not password.strip():
        raise UnconfiguredSMTP(f"请在运行环境中配置 {config.password_env} 发件授权码")
    return password


def plain_body(markdown: str, *, replace_images: bool = True) -> str:
    if replace_images:
        markdown = MECHANISM_IMAGE.sub(lambda match: f"{match[1]}见图文附件。", markdown)
    body = LINK_PATTERN.sub(lambda m: f"{m[1]} <{m[2]}>", markdown)
    body = re.sub(r"(?m)^#{1,6} ", "", body)
    body = re.sub(r"(?m)^> ", "", body)
    body = body.replace("**", "").replace("\r\n", "\n").strip()
    if len(body) <= BODY_LIMIT:
        return body + "\n"
    initial = body[:BODY_LIMIT]
    boundary = initial.rfind("\n\n")
    shortened = initial[:boundary] if boundary >= BODY_LIMIT // 2 else initial
    return shortened.rstrip() + "\n\n完整报告见 Markdown 附件。\n"


def mechanism_images(markdown: str, report_path: Path) -> dict[str, bytes]:
    if report_path.name != "report.md":
        return {}
    base = report_path.resolve().parent / "mechanisms"
    images = {}
    for match in MECHANISM_IMAGE.finditer(markdown):
        relative = match[2]
        if relative in images:
            continue
        image = base / Path(relative).name
        try:
            if (base.is_symlink() or image.is_symlink() or not image.is_file()
                    or image.stat().st_size > 1_500_000):
                continue
            contents = image.read_bytes()
        except OSError:
            continue
        if contents.startswith(PNG_SIGNATURE):
            images[relative] = contents
    return images


def html_body(markdown: str, content_ids: dict[str, str]) -> str:
    preview = plain_body(markdown, replace_images=False)
    blocks = ['<html><body><div style="font-family:Arial,sans-serif;line-height:1.55">']
    cursor = 0
    for match in MECHANISM_IMAGE.finditer(preview):
        text = escape(preview[cursor:match.start()]).replace("\n", "<br>\n")
        blocks.append(text)
        if cid := content_ids.get(match[2]):
            blocks.append(
                f'<p><img src="cid:{cid}" alt="{match[1]}" width="620" '
                'style="display:block;width:100%;max-width:620px;height:auto"></p>'
            )
        cursor = match.end()
    blocks.append(escape(preview[cursor:]).replace("\n", "<br>\n"))
    blocks.append("</div></body></html>")
    return "\n".join(blocks)


def prepare_message(config: MailConfig, report_path: Path, period_end: date | None) -> EmailMessage:
    markdown = report_path.read_text(encoding="utf-8-sig")
    if not markdown.strip():
        raise ValueError("报告为空，请先生成周报")
    msg = EmailMessage()
    msg["From"] = Address(display_name="植物囊泡与肠脑轴文献监测", addr_spec=config.from_address)
    msg["To"] = Address(addr_spec=config.to_address)
    title = "植物囊泡与肠脑轴研究周报"
    msg["Subject"] = f"{title}｜{period_end.isoformat()}" if period_end else title
    msg["Date"] = formatdate()
    domain = config.from_address.rsplit("@", 1)[1]
    if period_end:
        sender_hash = hashlib.sha256(config.from_address.encode("ascii")).hexdigest()[:16]
        msg["Message-ID"] = f"<plant-ev-weekly.{period_end.isoformat()}.{sender_hash}@{domain}>"
    else:
        msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(plain_body(markdown))
    filename = (f"plant-ev-weekly-{period_end.isoformat()}.md" if period_end
                else "plant-ev-weekly.md")
    images = mechanism_images(markdown, report_path)
    if images:
        image_ids = {path: make_msgid(domain=domain) for path in images}
        msg.add_alternative(html_body(markdown, {path: cid[1:-1] for path, cid in image_ids.items()}),
                            subtype="html")
        html_part = msg.get_body(preferencelist=("html",))
        with BytesIO() as output:
            with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr(filename, markdown.encode("utf-8"))
                for path, contents in images.items():
                    html_part.add_related(contents, maintype="image", subtype="png", cid=image_ids[path],
                                          disposition="inline", filename=Path(path).name)
                    archive.writestr(path, contents)
            msg.add_attachment(output.getvalue(), maintype="application", subtype="zip",
                               filename=filename.removesuffix(".md") + "-figures.zip")
    msg.add_attachment(markdown, subtype="markdown", filename=filename)
    return msg


def communicate(config: MailConfig, password: str, message: EmailMessage | None) -> None:
    client = None
    try:
        tls = ssl.create_default_context()
        if config.security == "ssl":
            client = smtplib.SMTP_SSL(config.host, config.port, timeout=25, context=tls)
        else:
            client = smtplib.SMTP(config.host, config.port, timeout=25)
            client.starttls(context=tls)
        client.login(config.username, password)
        if message is not None:
            refused = client.send_message(message, from_addr=config.from_address, to_addrs=[config.to_address])
            if refused:
                raise DeliveryError("SMTP 服务器拒收本期周报")
    except smtplib.SMTPAuthenticationError as error:
        raise DeliveryError("SMTP 验证失败，请核对发件账号、授权码及 SMTP 服务设置") from error
    except smtplib.SMTPResponseException as error:
        raise DeliveryError(f"SMTP 服务器返回错误 {error.smtp_code}") from error
    except (smtplib.SMTPException, OSError, UnicodeError) as error:
        raise DeliveryError(f"SMTP 连接或投递失败（{type(error).__name__}）") from error
    finally:
        if client is not None:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):
                client.close()


def send_report(config_path: Path, report_path: Path, period_end: date) -> None:
    config = read_config(config_path)
    password = smtp_password(config)
    message = prepare_message(config, report_path, period_end)
    communicate(config, password, message)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "mail-config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="检查邮件配置和发件授权码")
    check.add_argument("--connect", action="store_true", help="测试 SMTP 登录")
    for name in ("preview", "send"):
        command = commands.add_parser(name, help="预览邮件" if name == "preview" else "发送周报")
        command.add_argument("report", type=Path)
        command.add_argument("--period-end", type=date.fromisoformat, required=(name == "send"))
    options = parser.parse_args()
    try:
        if options.command == "send":
            send_report(options.config, options.report, options.period_end)
            print("SMTP 服务器已接受本期周报。")
            return 0
        config = read_config(options.config)
        if options.command == "check":
            password = smtp_password(config)
            if options.connect:
                communicate(config, password, None)
            print("SMTP 登录成功。" if options.connect else "邮件配置和发件授权码已就绪。")
        else:
            message = prepare_message(config, options.report, options.period_end)
            print(f"收件人 {message['To']}\n主题 {message['Subject']}\n")
            print(message.get_body(preferencelist=("plain",)).get_content(), end="")
    except UnconfiguredSMTP as error:
        print(str(error), file=sys.stderr)
        return 4
    except DeliveryError as error:
        print(str(error), file=sys.stderr)
        return 5
    except (ValueError, OSError) as error:
        print(f"无法准备邮件（{error}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

