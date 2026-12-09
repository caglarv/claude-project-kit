#!/usr/bin/env python3
"""secret_filter.py — replaces passwords, API keys and tokens with "[SECRET]" before text is written to disk.

Used by safety_net.py (the user's last messages), claim_check.py (log summary) and decisions.py.
No network, no model, regular expressions only. A false positive is harmless (a word becomes "[SECRET]");
a false negative is not, so the formats are broad.
Your own literal values (e.g. a client password): .claude/state/secret_extras.txt, one value per line,
'#' starts a comment. Without that file only the built-in formats apply.

How it works: every format is searched both in the raw text and in the text with invisible characters
(Unicode "Cf": zero-width space, joiners …) removed; the spans found are mapped back to the raw text,
merged and hidden in one pass. So a key split like "sk-ant-ab<invisible>cd…" is still caught and emoji
stay intact. A value is hidden whole or not at all — no half tail is left behind.
In "name = value" forms a placeholder value (changeme, YOUR_API_KEY, ${PASSWORD}, <token>, ******) is not
hidden; status lines such as "password: none" stay as they are because the value is short.

Source: avenoxbeyin beyin_v3_secrets.py (MIT License, Copyright (c) 2026 Avenox; github.com/avenoxai/avenoxbeyin,
3.23.0) — the format list, the invisible-character approach, the curl/XML/flag/Basic forms and the placeholder
list were adapted; the code was rewritten and simplified for this kit.
CLI: `echo text | python3 secret_filter.py` prints the filtered text (for testing).
"""
import base64
import binascii
import os
import re
import sys
import unicodedata

LABEL = "[SECRET]"

_TR_NAME = r"(?:parola(?:sı)?|(?:şifre|sifre)m?)"  # Turkish words for "password"
_KEY_NAME = (r"(?:api[_ -]?key|apikey|access[_ -]?token|auth[_ -]?token|token"
             r"|secret(?:[_ -]?access)?[_ -]?key|private[_ -]?key"
             r"|(?:client|encryption|signing|master)[_ -]?(?:key|secret)"
             r"|(?:account|shared[_ -]?access)[_ -]?key"
             r"|secret|password|passwd|passphrase|" + _TR_NAME + ")")

# "name = value" (api_key = "...", PASSWORD: xyz, "token": "...", authToken=...). Value ≥8 chars.
# After the key word only `_suffix` parts may follow (SECRET_KEY, TOKEN_V2), so ordinary words such as
# tokenizer, secretary, maxTokens are not hidden. The value is a named group, for the placeholder check.
_ASSIGN = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])["']?[A-Za-z0-9_]*""" + _KEY_NAME +
    r"""(?:_[A-Za-z0-9]+)*["']?\s*(?::=|=>|[:=])\s*"""
    r"""(?P<value>"[^"\s]{8,}"|'[^'\s]{8,}'|[^\s"',;]{7,}[^\s"',;`])""")
# An unquoted value does not end in `: in "`API_KEY=abc…`" the closing backtick of the inline code stays,
# and "`TOKEN=${X:-}`" is recognised as a placeholder. A ` INSIDE the value is part of it (no tail is left).

# Long command-line flag: --password X, --client-secret X, --with-token X. An unquoted value must contain a
# digit ("the --password flag" stays text). --password-file, --no-password and a following flag are not hidden.
_FLAG = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])--(?!no-)(?:[a-z][a-z0-9]*-){0,3}""" + _KEY_NAME +
    r"""(?![A-Za-z0-9_-])(?:[ \t]+|=)(?!-)"""
    r"""(?P<value>"[^"\r\n]{8,}"|'[^'\r\n]{8,}'|(?=[^\s,;]*\d)[^\s"',;]{7,}[^\s"',;`])""")

# XML: <password>...</password>, <ns:api_key a="b">...</ns:api_key> — tag closed on the same line.
_XML = re.compile(
    r"(?i)<(?P<tag>(?:[a-z_][a-z0-9_.-]{0,64}:)?[a-z0-9_.-]{0,64}" + _KEY_NAME +
    r")(?:[ \t][^<>\r\n]{0,256})?(?<!/)>[ \t]*(?P<value>[^<>\s]{8,})[ \t]*</(?P=tag)[ \t]*>")

# curl -u user:password / --user user:password (a bare "admin" or "admin:" stays text).
_CURL = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])curl(?:\.exe)?[^\r\n;|&]{0,512}?[ \t](?:-u[ \t]+|--user(?:[ \t]+|=))"""
    r"""(?P<value>"[^"\r\n:]*:[^"\r\n]+"|'[^'\r\n:]*:[^'\r\n]+'|(?!-)[^ \t\r\n"':;,`]*:[^ \t\r\n"';,`]+)""")

# Authorization: Basic <base64> — hidden only if it decodes to "user:password".
_BASIC = re.compile(r"(?i)\bbasic[ \t]+(?P<value>[A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])")

# If the whole value is one of these, it is a placeholder, not a secret.
_PLACEHOLDER_WORDS = frozenset("""pass passwd password secret token apikey api_key api-key passphrase
changeme change_me change-me changeit placeholder redacted [redacted] [secret] [gizli] your_password your-password
your_secret your-secret your_token your-token your_api_key your-api-key your_passphrase your-passphrase
none null empty undefined""".split())
_PLACEHOLDER_TEMPLATE = re.compile(
    r"(?:\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^{}\s]+\}|\([^()\s]+\))|#\{[^{}\s]+\}|\{\{[^{}\s]+\}\}"
    r"|%[A-Za-z_][A-Za-z0-9_]*%|@[A-Za-z0-9_.-]+@|<[^<>\s]+>)")


def _placeholder(value: str) -> bool:
    v = value.strip("\"'")
    k = v.lower()
    if k in _PLACEHOLDER_WORDS or k.startswith(("your_", "your-", "<your")):
        return True
    if len(set(k)) == 1 and k[0] in "*•x._-?":
        return True
    return _PLACEHOLDER_TEMPLATE.fullmatch(v) is not None


# Turkish prose: "secret: değiştirilmedi." ("was not changed.") — only lower case, contains a letter specific
# to Turkish, ends in a VERB suffix (-di/-miş/-iyor/-medi/-acak…) and a sentence mark. Upper case and any
# non-verb ending are excluded so a letters-and-dot password ("Şifremçokgizli.") is still hidden; any value
# with a digit or symbol is always hidden. English prose after "secret:" is not exempted.
_TR_PROSE = re.compile(
    r"(?=[a-zçğıöşü]*[çğıöşü])[a-zçğıöşü]{2,}"
    r"(?:[dt][ıiuü]|m[ıiuü]ş|[ıiuü]?yor|m[ae]d[ıi]|m[ae]z|[ae]c[ae]k|l[ae]r)[.!?…]")


def _tr_prose(value: str) -> bool:
    return _TR_PROSE.fullmatch(value.strip("\"'")) is not None


def _p(prefix, rest):
    """A format with a fixed prefix; no letter or digit may come before the prefix."""
    return re.compile(prefix + r"(?<![A-Za-z0-9_]" + prefix + ")" + rest)


# Plain formats: the whole match is the secret.
PATTERNS = (
    # PEM private key block (whole), then a bare header + body lines (even if the end is cut off)
    re.compile(r"-----BEGIN (?P<kind>[A-Z0-9 ]*PRIVATE KEY)-----(?:(?!-----(?:BEGIN|END) )[\s\S])*-----END (?P=kind)-----"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/]{4,}={0,2}(?=[ \t]*(?:\r?\n|\Z)))*"),
    # user:password@ inside a URL
    re.compile(r"(?<=://)[^/\s?#:@]*:[^/\s?#@]+(?=@)"),
    # ?token=... &password=... and the Azure SAS signature sig=
    re.compile(r"(?i)(?<=[?&])" + _KEY_NAME + r"=[^&\s]{6,}"),
    re.compile(r"""(?i)(?<=[?&])sig=[^&\s#<>"'`)]{16,}"""),
    # Copied authorization headers
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"(?i)\bauthorization[ \t]*:[ \t]*(?:token|api-?key)[ \t]+[A-Za-z0-9._~+/=-]{8,}"),
    # Code hosting
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,255}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,255}(?![A-Za-z0-9_-])"),
    _p(r"gl", r"(?:(?:rt|dt|ft|soat|ffct|cbt|imt|agent)-[A-Za-z0-9_-]{20,}|ptt-[a-f0-9]{40}|oas-[A-Za-z0-9_-]{64})(?![A-Za-z0-9_-])"),
    # AI providers
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,255}(?![A-Za-z0-9_-])"),   # OpenAI / Anthropic
    re.compile(r"\bhf_[A-Za-z0-9]{34}(?![A-Za-z0-9])"),                           # Hugging Face
    _p(r"api_org_", r"[A-Za-z]{34}(?![A-Za-z0-9])"),
    _p(r"gsk_", r"[A-Za-z0-9]{52}(?![A-Za-z0-9_])"),                              # Groq
    _p(r"xai-", r"[A-Za-z0-9_]{80}(?![A-Za-z0-9_-])"),                            # xAI
    _p(r"r8_", r"[A-Za-z0-9_-]{37}(?![A-Za-z0-9_-])"),                            # Replicate
    _p(r"nvapi-", r"[A-Za-z0-9_-]{64}(?![A-Za-z0-9_-])"),                         # NVIDIA
    _p(r"pplx-", r"[A-Za-z0-9]{48}(?![A-Za-z0-9])"),                              # Perplexity
    re.compile(r"\bapify_api_[A-Za-z0-9]{20,}\b"),                                # Apify
    # Cloud and infrastructure
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),                                 # AWS
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),      # Google API
    _p(r"ya29\.", r"[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"),                        # Google OAuth access
    _p(r"GOCSPX-", r"[A-Za-z0-9_-]{28}(?![A-Za-z0-9_-])"),                        # Google OAuth client
    re.compile(r"Q~(?<=(?<![A-Za-z0-9_~.-])[A-Za-z0-9_~.]{3}\dQ~)[A-Za-z0-9_~.-]{31,34}(?![A-Za-z0-9_~.-])"),  # Azure AD
    _p(r"LTAI", r"[A-Za-z0-9]{20}(?![A-Za-z0-9])"),                               # Alibaba
    _p(r"do", r"[opr]_v1_[a-f0-9]{64}(?![A-Za-z0-9_])"),                          # DigitalOcean
    _p(r"hv", r"(?:s\.[A-Za-z0-9_-]{90,120}|b\.[A-Za-z0-9_-]{138,300})(?![A-Za-z0-9_-])"),  # Vault
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{14}\.atlasv1\.[A-Za-z0-9_=-]{60,70}(?![A-Za-z0-9_=-])"),  # Terraform
    _p(r"HRKU-AA", r"[A-Za-z0-9_-]{58}(?![A-Za-z0-9_-])"),                        # Heroku
    _p(r"dapi", r"[a-f0-9]{32}(?:-[0-9])?(?![A-Za-z0-9])"),                       # Databricks
    _p(r"sb_secret_", r"[A-Za-z0-9_-]{20,100}(?![A-Za-z0-9_-])"),                 # Supabase
    _p(r"sbp_", r"[a-z0-9]{40}(?![A-Za-z0-9_])"),
    _p(r"dckr_pat_", r"[A-Za-z0-9_-]{27}(?![A-Za-z0-9_-])"),                      # Docker Hub
    _p(r"pul-", r"[a-f0-9]{40}(?![A-Za-z0-9])"),                                  # Pulumi
    _p(r"sntryu_", r"[a-f0-9]{64}(?![A-Za-z0-9_])"),                              # Sentry
    _p(r"pscale_", r"(?:tkn|pw|oauth)_[A-Za-z0-9_=.-]{31,63}[A-Za-z0-9_=-](?![A-Za-z0-9_=-])"),  # PlanetScale
    _p(r"ops_eyJ", r"[A-Za-z0-9+/]{250,}={0,3}"),                                 # 1Password
    _p(r"AGE-SECRET-KEY-1", r"[QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L]{58}(?![A-Za-z0-9])"),
    # Payments and commerce
    re.compile(r"\b[sr]k_(?:live|test|prod)_[A-Za-z0-9]{16,255}\b"),             # Stripe
    _p(r"whsec_", r"[A-Za-z0-9+/]{24,100}={0,2}(?![A-Za-z0-9+/=])"),              # Stripe/Svix webhook
    _p(r"shp", r"(?:at|ca|pa|ss)_[a-fA-F0-9]{32}(?![A-Za-z0-9_])"),               # Shopify
    _p(r"sq0atp-", r"[A-Za-z0-9_-]{22,60}(?![A-Za-z0-9_-])"),                     # Square
    _p(r"EAAA", r"[A-Za-z0-9_-]{22,60}(?![A-Za-z0-9_-])"),
    _p(r"shippo_", r"(?:live|test)_[a-fA-F0-9]{40}(?![A-Za-z0-9_])"),
    _p(r"duffel_", r"(?:test|live)_[A-Za-z0-9_=-]{43}(?![A-Za-z0-9_=-])"),
    # Messaging and work tools
    re.compile(r"\bxox[abeoprs]-[0-9]+-[A-Za-z0-9-]{8,255}\b"),                   # Slack
    re.compile(r"\bxapp-[0-9]+-[A-Za-z0-9-]{8,255}\b"),
    _p(r"hooks\.slack\.com/", r"(?:services|workflows|triggers)/[A-Za-z0-9+/]{43,120}(?![A-Za-z0-9+/])"),
    _p(r"discord", r"(?:app)?\.com/api(?:/v[0-9]{1,2})?/webhooks/[0-9]{17,20}/[A-Za-z0-9_-]{60,80}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_.-])[MNO][A-Za-z0-9_-]{22,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,40}(?![A-Za-z0-9_-])"),  # Discord bot
    re.compile(r"\b[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"),             # Telegram bot (old form)
    re.compile(r"(?<![A-Za-z0-9_:])[0-9]{5,16}:A[A-Za-z0-9_-]{34}(?![A-Za-z0-9_-])"),  # Telegram bot
    _p(r"ntn_", r"[0-9]{11}[A-Za-z0-9]{35}(?![A-Za-z0-9])"),                      # Notion
    _p(r"lin_api_", r"[A-Za-z0-9]{40}(?![A-Za-z0-9])"),                           # Linear
    _p(r"ATATT3", r"[A-Za-z0-9_=-]{186}(?![A-Za-z0-9_=-])"),                      # Atlassian
    _p(r"PMAK-", r"[a-fA-F0-9]{24}-[a-fA-F0-9]{34}(?![A-Za-z0-9])"),             # Postman
    _p(r"xkeysib-", r"[a-f0-9]{64}-[A-Za-z0-9]{16}(?![A-Za-z0-9])"),             # Brevo
    re.compile(r"(?<![A-Za-z0-9_.-])SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"),  # SendGrid
    _p(r"SK", r"[0-9a-fA-F]{32}(?![A-Za-z0-9_])"),                                # Twilio
    # Package registries
    re.compile(r"\bnpm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"),
    _p(r"pypi-AgEIcHlwaS5vcmc", r"[A-Za-z0-9_-]{50,1000}(?![A-Za-z0-9_-])"),
    _p(r"rubygems_", r"[a-f0-9]{48}(?![A-Za-z0-9_])"),
    # JWT: eyJ… three (five if encrypted) dot-separated parts
    re.compile(r"(?<![A-Za-z0-9_.-])eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]{10,}){2}(?:\.[A-Za-z0-9_-]+){0,2}(?![A-Za-z0-9_-])"),
    # crypto wallet private key: 0x + 64 hex (an address is 40 hex and is left alone)
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
)

# Formats where only the "value" group is hidden, after the placeholder check.
VALUED = (_ASSIGN, _FLAG, _XML, _CURL)


def _extras():
    """Literal values from .claude/state/secret_extras.txt (not regexes); [] if unreadable or a symlink."""
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    path = os.path.join(root, ".claude", "state", "secret_extras.txt")
    try:
        if os.path.islink(path) or os.path.getsize(path) > 64 * 1024:
            return []
        with open(path, encoding="utf-8") as f:
            return sorted({s.strip() for s in f if len(s.strip()) >= 4 and not s.lstrip().startswith("#")},
                          key=len, reverse=True)
    except OSError:
        return []


def _basic_is_secret(value: str) -> bool:
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
    except (binascii.Error, ValueError):
        return False
    return b":" in decoded and not decoded.endswith(b":")


def _spans(text: str, extras) -> list:
    """[start, end) spans in text to hide."""
    out = []
    for value in extras:
        i = text.find(value)
        while i != -1:
            out.append((i, i + len(value)))
            i = text.find(value, i + len(value))
    for p in PATTERNS:
        out.extend(m.span() for m in p.finditer(text))
    for p in VALUED:
        for m in p.finditer(text):
            if not _placeholder(m.group("value")) and not _tr_prose(m.group("value")):
                out.append(m.span("value"))
    for m in _BASIC.finditer(text):
        if _basic_is_secret(m.group("value")):
            out.append(m.span("value"))
    return out


def scrub(text: str) -> str:
    """Replaces secrets with LABEL. On any internal error it hides the WHOLE text (the safe side)."""
    if not text:
        return text
    try:
        extras = _extras()
        spans = _spans(text, extras)
        # Search the text without invisible (Cf) characters too and map the spans back to the raw text.
        if not text.isascii():
            pos = [i for i, c in enumerate(text) if unicodedata.category(c) != "Cf"]
            if len(pos) < len(text):
                plain = "".join(text[i] for i in pos)
                for start, end in _spans(plain, extras):
                    if end > start:
                        spans.append((pos[start], pos[end - 1] + 1))
        if not spans:
            return text
        spans.sort()
        merged = [list(spans[0])]
        for start, end in spans[1:]:
            if start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        parts, prev = [], 0
        for start, end in merged:
            parts.append(text[prev:start])
            parts.append(LABEL)
            prev = end
        parts.append(text[prev:])
        return "".join(parts)
    except Exception:
        return LABEL


if __name__ == "__main__":
    sys.stdout.write(scrub(sys.stdin.read()))
