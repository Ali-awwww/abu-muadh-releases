#!/usr/bin/env python3
"""كاشف النشر التلقائي: يفحص مصادر تطبيقات الباني كل ٥ دقائق من المرآة العامة.

لماذا الفحص الدوري من المرآة لا محفّز دفع من المصدر؟ سير العمل داخل
المستودعات الخاصة متوقف بسبب فوترة GitHub، فمحفّز هناك لن يعمل أصلاً.
المرآة عامة ومشغّلاتها مجانية، وأسرار المصادر موجودة في بيئة
release-build، فلا رمز جديد ولا خطوة على علي.

القرار لكل تطبيق:
- نسخة المصدر أعلى من أعلى منشور مستقر: إرسال build-app بالـSHA الكامل.
- مساوية أو أقل ودفع حديث: تنبيه فوري (قضية في المرآة) بلا نشر، مع السبب.
- بناء بنفس التطبيق والنسخة جارٍ أو فشل: لا إرسال مكرر.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.github.com"

APPS = {
    "showcase":    {"repo_env": "SHOWCASE_SOURCE_REPO",  "token_env": "SOURCE_WRITE_TOKEN",
                    "prefix": "showcase-v",    "version_file": "package.json"},
    "ai-control":  {"repo_env": "AI_CONTROL_SOURCE_REPO", "token_env": "AI_CONTROL_SOURCE_WRITE_TOKEN",
                    "prefix": "ai-control-v",  "version_file": "build.gradle.kts"},
    "phone-agent": {"repo_env": "AGENT_SOURCE_REPO",      "token_env": "AGENT_SOURCE_WRITE_TOKEN",
                    "prefix": "phone-agent-v", "version_file": "app/build.gradle.kts"},
    "cloner":      {"repo_env": "CLONER_SOURCE_REPO",     "token_env": "CLONER_SOURCE_WRITE_TOKEN",
                    "prefix": "cloner-v",      "version_file": "app/build.gradle.kts"},
    "vibe":        {"repo_env": "VIBE_SOURCE_REPO",       "token_env": "VIBE_SOURCE_WRITE_TOKEN",
                    "prefix": "vibe-v",        "version_file": "app/build.gradle.kts"},
}

# دفع بلا رفع نسخة يُنبَّه عنه إن كان حديثاً فقط، حتى لا تُفتح تنبيهات
# عن دفعات قديمة عند أول تشغيل، ولا يتكرر التنبيه كل فحص.
ALERT_WINDOW_MINUTES = 20


def parse_version(text):
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return tuple(int(p) for p in m.groups()) if m else None


def extract_version(app, content):
    if app == "showcase":
        return json.loads(content).get("version")
    m = re.search(r'versionName\s*=\s*"([^"]+)"', content)
    return m.group(1) if m else None


def highest_published(releases, prefix):
    best = None
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or ""
        if not tag.startswith(prefix):
            continue
        ver = parse_version(tag[len(prefix):])
        if ver and (best is None or ver > best):
            best = ver
    return best


def decide(src_ver, pub_ver, commit_age_minutes, run_states):
    """run_states: حالات تشغيلات بناء سابقة لنفس التطبيق والنسخة."""
    if src_ver is None:
        return ("error", "version unreadable in source")
    if pub_ver is not None and src_ver <= pub_ver:
        if commit_age_minutes is not None and commit_age_minutes <= ALERT_WINDOW_MINUTES:
            kind = "duplicate" if src_ver == pub_ver else "lower"
            return ("alert_no_bump", kind)
        return ("skip", "not newer than published")
    if any(s in ("queued", "in_progress", "waiting", "requested", "pending")
           for s in run_states):
        return ("skip", "build already running for this version")
    if "failure" in run_states or "cancelled" in run_states:
        return ("skip", "build already failed for this version; alert was sent")
    return ("dispatch", "newer than published")


def api(method, path, token, body=None, raw=False):
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github.raw+json" if raw
                   else "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    data = json.dumps(body).encode() if body is not None else None
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data=data, timeout=30) as resp:
        payload = resp.read()
        if raw:
            return payload.decode("utf-8", "replace")
        return json.loads(payload) if payload else None


def ensure_issue(mirror, token, title, body):
    issues = api("GET", f"/repos/{mirror}/issues?state=all&per_page=100", token)
    if any(i.get("title") == title for i in issues):
        print(f"OK: alert already exists: {title}")
        return
    api("POST", f"/repos/{mirror}/issues", token,
        {"title": title, "body": body})
    print(f"ALERT: {title}")


def main():
    mirror = os.environ["GITHUB_REPOSITORY"]
    gh_token = os.environ["GH_TOKEN"]
    now = datetime.now(timezone.utc)
    failures = 0

    releases = []
    for page in (1, 2, 3):
        batch = api("GET", f"/repos/{mirror}/releases?per_page=100&page={page}",
                    gh_token)
        releases.extend(batch)
        if len(batch) < 100:
            break

    runs = api("GET",
               f"/repos/{mirror}/actions/workflows/build-app.yml/runs?per_page=50",
               gh_token).get("workflow_runs", [])

    for app, cfg in APPS.items():
        try:
            repo = os.environ.get(cfg["repo_env"], "")
            token = os.environ.get(cfg["token_env"], "")
            if not repo or not token:
                raise RuntimeError(f"source secrets missing for {app}")
            commit = api("GET", f"/repos/{repo}/commits/main", token)
            sha = commit["sha"]
            committed = datetime.fromisoformat(
                commit["commit"]["committer"]["date"].replace("Z", "+00:00"))
            age_min = (now - committed).total_seconds() / 60
            content = api("GET",
                          f"/repos/{repo}/contents/{cfg['version_file']}?ref={sha}",
                          token, raw=True)
            src_ver = parse_version(extract_version(app, content) or "")
            pub_ver = highest_published(releases, cfg["prefix"])
            ver_text = ".".join(map(str, src_ver)) if src_ver else "?"
            run_states = [
                (r.get("conclusion") or r.get("status"))
                for r in runs
                if (r.get("display_title") or "").startswith(
                    f"Build {app} {ver_text}")
            ]
            action, reason = decide(src_ver, pub_ver, age_min, run_states)
            pub_text = ".".join(map(str, pub_ver)) if pub_ver else "none"
            print(f"{app}: source {ver_text} published {pub_text} -> "
                  f"{action} ({reason})")
            if action == "dispatch":
                api("POST",
                    f"/repos/{mirror}/actions/workflows/build-app.yml/dispatches",
                    gh_token,
                    {"ref": "main",
                     "inputs": {"app": app, "version": ver_text,
                                "source_ref": sha, "skip_delta": "false"}})
                print(f"OK: dispatched build {app} {ver_text}")
            elif action == "alert_no_bump":
                ensure_issue(
                    mirror, gh_token,
                    f"تنبيه نشر تلقائي: دفع بلا رفع نسخة — {app} {ver_text} ({sha[:7]})",
                    f"وصل دفع جديد إلى مصدر {app} لكن نسخته {ver_text} "
                    f"{'مساوية للمنشورة' if reason == 'duplicate' else 'أقل من المنشورة'} "
                    f"({pub_text})، فلم يُنشر شيء. ارفع رقم النسخة وادفع من جديد "
                    f"ليُنشر تلقائياً بالدلتا والموقع.")
            elif action == "error":
                failures += 1
                ensure_issue(
                    mirror, gh_token,
                    f"تنبيه نشر تلقائي: نسخة {app} غير مقروءة ({now:%Y-%m-%d})",
                    f"تعذّرت قراءة نسخة {app} من مصدره، فلم يُنشر شيء. "
                    f"السبب: {reason}.")
        except Exception as exc:  # تنبيه فوري ولا إيقاف بقية التطبيقات
            failures += 1
            print(f"FAILED: {app}: {type(exc).__name__}")
            try:
                ensure_issue(
                    mirror, gh_token,
                    f"تنبيه نشر تلقائي: فشل فحص {app} ({now:%Y-%m-%d})",
                    f"فشل فحص مصدر {app} في النشر التلقائي "
                    f"({type(exc).__name__})، فلم يُنشر له شيء في هذه الجولة. "
                    f"سيُعاد الفحص بعد ٥ دقائق.")
            except Exception:
                print(f"FAILED: alert for {app} could not be created")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
