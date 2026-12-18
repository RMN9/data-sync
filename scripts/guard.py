#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сторож публичного репозитория: ищем утечки ПЕРЕД коммитом.

Что ищем: почты (кроме служебных), ключи и токены, приватные пути и файлы,
локальные адреса. Нашлась хоть одна зацепка — печатаем
«файл:строка → правило» и выходим с кодом 1: коммита не будет, в паблик
ничего не уйдёт.

Правила собираются из кусочков, чтобы сам сторож не совпадал с ними.
Значения находок НЕ печатаются — только имя правила.

    python3 -B scripts/guard.py                     # проверить текущий каталог
    python3 -B scripts/guard.py --root DIR          # проверить другой каталог
    git log -p | python3 -B scripts/guard.py --stdin   # проверить текст (историю)
"""
import argparse
import os
import re
import sys

SELF = os.path.basename(__file__)
MAX_BYTES = 3 * 1024 * 1024
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
BAD_NAMES = re.compile(
    r"(^|/)(\.env.*|id_rsa.*|id_dsa.*|.*\.(pem|key|p12|pfx|ppk|jks)|"
    r"credentials.*|.*secret.*|.*token.*\.(txt|json|env))$", re.I)
EMAIL_OK = ("users.noreply.github.com", "noreply.github.com", "example.com",
            "example.org", "localhost")


def rules():
    """[(имя правила, регулярка)] — собрано по кусочкам, намеренно."""
    r = [
        ("токен GitHub", "gh" + r"[posu]_[A-Za-z0-9]{20,}"),
        ("токен GitHub (fine-grained)", "github" + r"_pat_[A-Za-z0-9_]{20,}"),
        ("ключ вида OpenAI", r"\bsk" + r"-[A-Za-z0-9_\-]{20,}"),
        ("ключ AWS", r"\bAK" + r"IA[0-9A-Z]{16}\b"),
        ("заголовок Authorization", "Bear" + r"er\s+[A-Za-z0-9._\-]{20,}"),
        ("приватный ключ", "-" * 5 + r"BEGIN [A-Z ]*PRIVATE KEY"),
        ("приватный путь", "/ro" + "ot/|/ho" + "me/[a-z0-9_]+/|" + r"C:\\Users\\"),
        ("локальный адрес", r"\b192\.168\.\d{1,3}\.\d{1,3}\b|"
                            r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|"
                            r"\b127\.0\.0\.1\b"),
    ]
    return [(name, re.compile(pat)) for name, pat in r]


# Для машинных фидов (out/, data/) правило «локальный адрес» не годится:
# подстрока вида 10.x.x.x в ценовых числах ничего не значит.
# Правила «анонимная сеть» (9150/9050/--proxy/socks5:///.onion) в наборе
# больше нет: 18.12.2026 его убрали — оно ловило те же ценовые числа по
# подстроке «9150» (например 87.915022 в дробной части) и валило Guard в CI.
# В этих каталогах ищем только настоящие секреты, ключи, почту и пути сервера.
DATA_DIRS = ("out", "data")
DATA_ONLY_RULES = {
    "токен GitHub", "токен GitHub (fine-grained)", "ключ вида OpenAI",
    "ключ AWS", "заголовок Authorization", "приватный ключ", "приватный путь",
}


def data_dir(rel):
    p = rel.replace(os.sep, "/")
    return any(p == d or p.startswith(d + "/") for d in DATA_DIRS)


def text_hits(text, rel=None):
    """[(позиция, имя правила)] по одному куску текста."""
    out = list(email_hits(text))
    for name, rx in rules():
        if rel and data_dir(rel) and name not in DATA_ONLY_RULES:
            continue
        for m in rx.finditer(text):
            out.append((m.start(), name))
    return sorted(out)


def email_hits(text):
    for m in re.finditer(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", text):
        val = m.group(0).lower()
        if any(val.endswith(x) for x in EMAIL_OK):
            continue
        if val.startswith("github-actions"):
            continue
        yield m.start(), "почта"


def line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def scan_file(path, rel):
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
            if b"\0" in head:
                return []
            if os.path.getsize(path) > MAX_BYTES:
                return []
            body = (head + f.read()).decode("utf-8", "replace")
    except OSError:
        return []
    return sorted(set("%s:%d → %s" % (rel, line_of(body, p), name)
                      for p, name in text_hits(body, rel)))


def walk(root):
    found = []
    files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, fn), root)
            if fn == SELF:
                continue
            files += 1
            if BAD_NAMES.search(rel.replace(os.sep, "/")):
                found.append("%s → недопустимое имя файла" % rel)
                continue
            found += scan_file(os.path.join(dirpath, fn), rel)
    return files, found


def main():
    ap = argparse.ArgumentParser(description="сторож публичного репо")
    ap.add_argument("--root", default=".")
    ap.add_argument("--stdin", action="store_true", help="проверить текст из stdin")
    args = ap.parse_args()

    if args.stdin:
        body = sys.stdin.read()
        hits = ["строка %d → %s" % (line_of(body, p), name)
                for p, name in text_hits(body)]
        if hits:
            for h in sorted(set(hits)):
                print(h)
            print("ИТОГ: найдено %d зацепок в тексте" % len(set(hits)))
            return 1
        print("текст чистый (%d символов, правил %d)" % (len(body), len(rules()) + 1))
        return 0

    files, found = walk(args.root)
    for line in found:
        print(line)
    if found:
        print("ИТОГ: найдено %d зацепок в %d файлах — коммит отменён" % (len(found), files))
        return 1
    print("чисто: файлов %d, правил %d" % (files, len(rules()) + 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
