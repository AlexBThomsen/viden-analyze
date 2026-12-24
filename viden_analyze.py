#!/usr/bin/env python3
"""
viden_analyze.py: a repository report for licensing a codebase.

Run it on your own computer against your local git clones. It writes three files:

  report.md          a readable summary
  report.json        the same numbers, machine readable
  viden-sample.zip   a few representative source files (optional), with developer names
                     and email addresses replaced by "Developer 1", developer1@example.invalid ...

Nothing is uploaded. Read the files, then email them yourself if you are happy with them.

What it measures, per repository and in total:
  - commits, merge commits, first and last commit date, commits per year
  - pull requests (GitHub) and merge requests (GitLab): total, merged, open
  - hand-written lines of code by language (scc, cloc or tokei if installed, else a built-in count).
    Third-party libraries, generated and minified files, bulk data and copies of the same file are
    counted separately, so the total is not inflated by a committed node_modules or similar
  - number of contributors and their email domains (names only with --names)
  - possible secrets (gitleaks if installed, else a built-in check) as file and line, never the value

Network: the only requests it makes are to the GitHub or GitLab API to count pull or merge
requests (through the gh / glab CLI when you are signed in, or a token from GITHUB_TOKEN /
GITLAB_TOKEN), and git clones if you use --github / --gitlab. --offline turns all of that off.

Needs Python 3.8+ and git. No packages to install. Source and README:
https://github.com/AlexBThomsen/viden-analyze

Examples
  python3 viden_analyze.py ~/code/my-repo
  python3 viden_analyze.py ~/code                      # every git repo found under ~/code
  python3 viden_analyze.py --github my-org --gitlab my-group/sub --clone-dir ./clones
  python3 viden_analyze.py ~/code --offline --no-sample

MIT licence. Viden Labs ApS, Denmark.
"""

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

VERSION = "1.2.1"
CONTACT = "team@viden-labs.com"

# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def run(cmd, cwd=None, timeout=1800, check=False):
    """Run a command without a shell. Returns (exit code, stdout, stderr)."""
    try:
        p = subprocess.run(
            cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return 127, "", "not found: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timed out: %s" % " ".join(cmd)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise RuntimeError("%s failed: %s" % (" ".join(cmd), err.strip()))
    return p.returncode, out, err


def git(repo, *args, timeout=1800):
    code, out, _ = run(["git", "-C", str(repo)] + list(args), timeout=timeout)
    return out if code == 0 else ""


def have(tool):
    return shutil.which(tool) is not None


def tool_version(tool, flag="--version"):
    code, out, err = run([tool, flag], timeout=30)
    text = (out or err).strip().splitlines()
    return text[0][:80] if text else "unknown"


# --------------------------------------------------------------------------------------------
# Finding repositories
# --------------------------------------------------------------------------------------------


def is_repo(path):
    return (path / ".git").exists()


def discover(paths, max_depth=3):
    """Every git working tree at or below the given paths (not descending into a repo)."""
    found = []
    for raw in paths:
        root = Path(raw).expanduser().resolve()
        if not root.is_dir():
            log("  skipped (not a folder): %s" % raw)
            continue
        if is_repo(root):
            found.append(root)
            continue
        stack = [(root, 0)]
        while stack:
            d, depth = stack.pop()
            if depth >= max_depth:
                continue
            try:
                children = sorted(p for p in d.iterdir() if p.is_dir() and not p.name.startswith("."))
            except OSError:
                continue
            for c in children:
                if c.name in ("node_modules", "vendor"):
                    continue
                if is_repo(c):
                    found.append(c)
                else:
                    stack.append((c, depth + 1))
    unique = []
    for r in found:
        if r not in unique:
            unique.append(r)
    return unique


def parse_remote(url):
    """git@host:a/b.git, https://host/a/b(.git), ssh://git@host:22/a/b.git -> (host, 'a/b')."""
    url = url.strip()
    if not url:
        return None, None
    m = re.match(r"^[\w.-]+@([\w.-]+):(?!\d+/)(.+?)(?:\.git)?/?$", url)
    if m:
        return m.group(1).lower(), m.group(2)
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return None, None
    if u.hostname and u.path:
        path = u.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return u.hostname.lower(), path
    return None, None


# --------------------------------------------------------------------------------------------
# Cloning from GitHub / GitLab (optional)
# --------------------------------------------------------------------------------------------


def http_json(url, headers=None, want_headers=False):
    req = urllib.request.Request(url, headers=dict({"User-Agent": "viden-analyze/" + VERSION}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read().decode("utf-8") or "null")
        return (body, dict(r.headers)) if want_headers else body


def gh_ready():
    return have("gh") and run(["gh", "auth", "status"], timeout=30)[0] == 0


def glab_ready(host):
    return have("glab") and run(["glab", "auth", "status", "--hostname", host], timeout=30)[0] == 0


def list_github(owner):
    """[(full_name, clone_url)] for an org or user."""
    if gh_ready():
        code, out, err = run(["gh", "repo", "list", owner, "--limit", "1000", "--json", "nameWithOwner,url"])
        if code == 0:
            return [(r["nameWithOwner"], r["url"] + ".git") for r in json.loads(out)]
        log("  gh repo list failed: %s" % err.strip())
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    repos = []
    for kind in ("orgs", "users"):
        page = 1
        try:
            while True:
                url = "https://api.github.com/%s/%s/repos?per_page=100&type=all&page=%d" % (kind, owner, page)
                batch = http_json(url, headers)
                repos += [(r["full_name"], r["clone_url"]) for r in batch]
                if len(batch) < 100:
                    break
                page += 1
            return repos
        except urllib.error.HTTPError as e:
            if kind == "users" or e.code not in (403, 404):
                log("  GitHub API error %s for %s" % (e.code, owner))
            if repos:
                return repos
    return repos


def list_gitlab(group, host):
    """[(path_with_namespace, clone_url)] for a group (with subgroups) or a user."""
    enc = urllib.parse.quote(group, safe="")
    if glab_ready(host):
        repos, page = [], 1
        while True:
            code, out, err = run(["glab", "api", "--hostname", host,
                                  "groups/%s/projects?include_subgroups=true&per_page=100&page=%d" % (enc, page)])
            if code != 0:
                code, out, err = run(["glab", "api", "--hostname", host,
                                      "users/%s/projects?per_page=100&page=%d" % (enc, page)])
            if code != 0:
                log("  glab api failed: %s" % err.strip())
                break
            batch = json.loads(out)
            repos += [(p["path_with_namespace"], p["http_url_to_repo"]) for p in batch]
            if len(batch) < 100:
                break
            page += 1
        return repos
    token = os.environ.get("GITLAB_TOKEN")
    headers = {"PRIVATE-TOKEN": token} if token else {}
    repos = []
    for kind in ("groups/%s/projects?include_subgroups=true" % enc, "users/%s/projects?x=1" % enc):
        page = 1
        try:
            while True:
                url = "https://%s/api/v4/%s&per_page=100&page=%d" % (host, kind, page)
                batch = http_json(url, headers)
                repos += [(p["path_with_namespace"], p["http_url_to_repo"]) for p in batch]
                if len(batch) < 100:
                    break
                page += 1
            return repos
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log("  GitLab API error %s for %s" % (e.code, group))
                return repos
    return repos


def clone_all(items, clone_dir):
    """Full clones (history is needed for commit counts). Existing clones are fetched, not re-cloned."""
    clone_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for full_name, url in items:
        target = clone_dir / full_name.replace("/", "__")
        if is_repo(target):
            log("  have %s, fetching" % full_name)
            run(["git", "-C", str(target), "fetch", "--all", "--tags", "--quiet"])
        else:
            log("  cloning %s" % full_name)
            code, _, err = run(["git", "clone", "--quiet", url, str(target)], timeout=7200)
            if code != 0:
                log("    failed: %s" % err.strip().splitlines()[-1:] )
                continue
        paths.append(target)
    return paths


# --------------------------------------------------------------------------------------------
# Git history
# --------------------------------------------------------------------------------------------


def git_stats(repo, include_names):
    s = {}
    s["shallow_clone"] = git(repo, "rev-parse", "--is-shallow-repository").strip() == "true"
    s["current_branch"] = git(repo, "symbolic-ref", "--short", "-q", "HEAD").strip() or "(detached)"
    s["commits_current_branch"] = int(git(repo, "rev-list", "--count", "HEAD").strip() or 0)
    s["merge_commits_current_branch"] = int(git(repo, "rev-list", "--count", "--merges", "HEAD").strip() or 0)
    s["commits_all_branches"] = int(git(repo, "rev-list", "--count", "--all").strip() or 0)
    s["merge_commits_all_branches"] = int(git(repo, "rev-list", "--count", "--merges", "--all").strip() or 0)
    s["branches"] = len([l for l in git(repo, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").splitlines()
                         if not l.endswith("/HEAD")])
    s["tags"] = len(git(repo, "tag").splitlines())

    out = git(repo, "log", "--all", "--use-mailmap", "--format=%at%x09%aE%x09%aN")
    times, per_year, authors, names = [], Counter(), Counter(), {}
    year_ago = time.time() - 365 * 86400
    active = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        t, email, name = int(parts[0]), parts[1].strip().lower(), parts[2].strip()
        times.append(t)
        per_year[dt.datetime.fromtimestamp(t, dt.timezone.utc).year] += 1
        key = email or name.lower()
        authors[key] += 1
        names.setdefault(key, name)
        if t >= year_ago:
            active.add(key)
    if times:
        s["first_commit"] = dt.datetime.fromtimestamp(min(times), dt.timezone.utc).strftime("%Y-%m-%d")
        s["last_commit"] = dt.datetime.fromtimestamp(max(times), dt.timezone.utc).strftime("%Y-%m-%d")
    else:
        s["first_commit"] = s["last_commit"] = None
    s["commits_per_year"] = {str(y): n for y, n in sorted(per_year.items())}
    s["contributors"] = len(authors)
    s["contributors_active_last_12_months"] = len(active)
    s["contributor_email_domains"] = dict(Counter(domain(e) for e in authors).most_common())
    if include_names:
        s["contributor_list"] = [{"name": names[k], "email": k, "commits": n} for k, n in authors.most_common()]
    s["_author_keys"] = sorted(authors)  # for de-duplicating across repos; not written to the report
    s["_identities"] = sorted(set((k, names[k]) for k in authors))  # for pseudonymising the sample; not written
    return s


def history_fingerprint(repo):
    """Identifies the git history without revealing it: a hash over every commit id, plus the newest and
    first commits. Running the tool again on the delivered repository must give the same values."""
    shas = sorted(set(git(repo, "rev-list", "--all").split()))
    roots = sorted(set(git(repo, "rev-list", "--max-parents=0", "--all").split()))
    return {
        "commit_set_sha256": hashlib.sha256("\n".join(shas).encode()).hexdigest(),
        "head": git(repo, "rev-parse", "HEAD").strip() or None,
        "root_commits": roots[:5],
    }


def _s(v):
    return "" if v is None else str(v)


def report_fingerprint(report):
    """SHA-256 over each repository's key numbers and history hash, the totals and the sample zip's hash.
    Editing any of them by hand breaks it. Same text as fingerprintText() in src/lib/report-verify.ts."""
    lines = ["|".join([_s(r["name"]), _s(r["fingerprint"]["commit_set_sha256"]), _s(r["git"]["commits_all_branches"]),
                       _s(r["code_lines"]), _s(r["git"]["contributors"])]) for r in report["repositories"]]
    t = report["totals"]
    lines.append("|".join(["totals", _s(t["repositories"]), _s(t["code_lines"]), _s(t["commits_all_branches"]),
                           _s(t["contributors"]), _s((report.get("sample") or {}).get("sha256"))]))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


EMAIL_RE = re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")
# "icon@2x.png" and similar are file names, not addresses; example and test domains are left alone.
NOT_EMAIL = re.compile(r"(?i)\.(png|jpe?g|gif|svg|webp|ico|js|mjs|ts|tsx|jsx|css|scss|json|html?)$|@(example|test|localhost)\b|\.(invalid|test|example|localhost)$")
# Git author names that are not people, or too common to replace safely.
NOT_PEOPLE = {"admin", "root", "ubuntu", "github", "gitlab", "unknown", "system", "deploy", "build", "server", "runner",
              "jenkins", "dependabot", "renovate", "user", "developer", "test", "tests", "travis", "circleci", "bot"}


def pseudonymiser(identities):
    """Replaces the developers' emails and names (from the git history) with Developer 1, 2..., and any other
    email address with person@example.invalid. Company names in copyright lines are not touched."""
    emails, names = {}, {}
    for i, (email, name) in enumerate(identities, 1):
        if email and "@" in email:
            emails[email.lower()] = "developer%d@example.invalid" % i
        clean = (name or "").strip()
        low = clean.lower()
        if len(clean) >= 4 and low not in NOT_PEOPLE and "[bot]" not in low and (" " in clean or len(clean) >= 5):
            names.setdefault(low, "Developer %d" % i)
    name_re = re.compile(r"(?<!\w)(%s)(?!\w)" % "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)),
                         re.IGNORECASE) if names else None

    def email_sub(m):
        e = m.group(0)
        if NOT_EMAIL.search(e):
            return e
        return emails.get(e.lower(), "person@example.invalid")

    def apply(text):
        text = EMAIL_RE.sub(email_sub, text)
        if name_re:
            text = name_re.sub(lambda m: names[m.group(0).lower()], text)
        return text
    return apply


def domain(email):
    if "@" not in email:
        return "(no email)"
    d = email.split("@", 1)[1]
    return "users.noreply.github.com" if d.endswith("users.noreply.github.com") else d


# --------------------------------------------------------------------------------------------
# Pull / merge requests
# --------------------------------------------------------------------------------------------

_last_call = [0.0]


def throttle(seconds):
    wait = _last_call[0] + seconds - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def github_prs(path):
    queries = {"total": "is:pr", "merged": "is:pr is:merged", "open": "is:pr is:open"}
    result, via = {}, None
    use_gh = gh_ready()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    for key, q in queries.items():
        query = "repo:%s %s" % (path, q)
        if use_gh:
            via = "gh"
            throttle(2.2)
            code, out, err = run(["gh", "api", "-X", "GET", "search/issues", "-f", "q=" + query, "-f", "per_page=1",
                                  "--jq", ".total_count"], timeout=120)
            if code != 0:
                return {"error": "gh api: " + (err.strip().splitlines() or ["failed"])[-1]}
            result[key] = int(out.strip())
        else:
            via = "api (token)" if token else "api (public, no token)"
            headers = {"Accept": "application/vnd.github+json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            url = "https://api.github.com/search/issues?per_page=1&q=" + urllib.parse.quote(query)
            for attempt in range(3):
                throttle(2.2 if token else 6.5)
                try:
                    result[key] = int(http_json(url, headers)["total_count"])
                    break
                except urllib.error.HTTPError as e:
                    if e.code in (403, 429) and attempt < 2:
                        log("    GitHub rate limit, waiting 60 s")
                        time.sleep(60)
                        continue
                    hint = " (private repo? sign in with `gh auth login` or set GITHUB_TOKEN)" if e.code in (404, 422) else ""
                    return {"error": "GitHub API %s%s" % (e.code, hint)}
                except (urllib.error.URLError, OSError) as e:
                    return {"error": "network: %s" % e}
    result["closed_unmerged"] = max(0, result["total"] - result["merged"] - result["open"])
    result["via"] = via
    return result


def gitlab_mrs(path, host):
    enc = urllib.parse.quote(path, safe="")
    states = {"total": "all", "merged": "merged", "open": "opened"}
    result, via = {}, None
    use_glab = glab_ready(host)
    token = os.environ.get("GITLAB_TOKEN")
    for key, state in states.items():
        endpoint = "projects/%s/merge_requests?state=%s&per_page=1" % (enc, state)
        if use_glab:
            via = "glab"
            code, out, err = run(["glab", "api", "--hostname", host, "-i", endpoint], timeout=120)
            if code != 0:
                return {"error": "glab api: " + (err.strip().splitlines() or ["failed"])[-1]}
            m = re.search(r"^x-total:\s*(\d+)", out, re.I | re.M)
            result[key] = int(m.group(1)) if m else None
        else:
            via = "api (token)" if token else "api (public, no token)"
            headers = {"PRIVATE-TOKEN": token} if token else {}
            try:
                _, h = http_json("https://%s/api/v4/%s" % (host, endpoint), headers, want_headers=True)
            except urllib.error.HTTPError as e:
                hint = " (private project? sign in with `glab auth login` or set GITLAB_TOKEN)" if e.code in (401, 403, 404) else ""
                return {"error": "GitLab API %s%s" % (e.code, hint)}
            except (urllib.error.URLError, OSError) as e:
                return {"error": "network: %s" % e}
            total = {k.lower(): v for k, v in h.items()}.get("x-total")
            result[key] = int(total) if total else None
    if None in (result.get("total"), result.get("merged"), result.get("open")):
        result["note"] = "GitLab does not return exact totals above 10,000; a missing number means more than 10,000"
    else:
        result["closed_unmerged"] = max(0, result["total"] - result["merged"] - result["open"])
    result["via"] = via
    return result


def review_requests(repo, gitlab_hosts, offline):
    if offline:
        return None
    host, path = parse_remote(git(repo, "remote", "get-url", "origin"))
    if not host:
        return {"error": "no 'origin' remote, so pull/merge requests were not counted"}
    if host == "github.com":
        return dict(platform="github", repository=path, **github_prs(path))
    if host == "gitlab.com" or host in gitlab_hosts or "gitlab" in host:
        return dict(platform="gitlab", repository=path, host=host, **gitlab_mrs(path, host))
    return {"error": "remote host %s is not GitHub or GitLab (use --gitlab-host for self-hosted GitLab)" % host}


# --------------------------------------------------------------------------------------------
# Files and lines of code
# --------------------------------------------------------------------------------------------

EXT_LANG = {
    ".py": "Python", ".pyi": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".jsx": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".java": "Java", ".kt": "Kotlin", ".kts": "Kotlin",
    ".scala": "Scala", ".go": "Go", ".rs": "Rust", ".c": "C", ".h": "C/C++ Header", ".cc": "C++", ".cpp": "C++",
    ".cxx": "C++", ".hpp": "C/C++ Header", ".hh": "C/C++ Header", ".cs": "C#", ".fs": "F#", ".vb": "Visual Basic",
    ".swift": "Swift", ".m": "Objective-C", ".mm": "Objective-C++", ".rb": "Ruby", ".php": "PHP", ".pl": "Perl",
    ".pm": "Perl", ".r": "R", ".jl": "Julia", ".lua": "Lua", ".dart": "Dart", ".ex": "Elixir", ".exs": "Elixir",
    ".erl": "Erlang", ".hs": "Haskell", ".ml": "OCaml", ".mli": "OCaml", ".clj": "Clojure", ".groovy": "Groovy",
    ".sh": "Shell", ".bash": "Shell", ".zsh": "Shell", ".ps1": "PowerShell", ".sql": "SQL", ".vue": "Vue",
    ".svelte": "Svelte", ".mbt": "MoonBit", ".zig": "Zig", ".nim": "Nim", ".sol": "Solidity", ".abap": "ABAP",
    ".al": "AL",  # Microsoft Dynamics 365 Business Central
    ".cob": "COBOL", ".cbl": "COBOL", ".f90": "Fortran", ".f": "Fortran", ".pas": "Pascal", ".ada": "Ada",
    ".adb": "Ada", ".v": "Verilog", ".sv": "SystemVerilog", ".vhd": "VHDL", ".vhdl": "VHDL", ".tf": "Terraform",
    ".proto": "Protocol Buffers", ".graphql": "GraphQL", ".html": "HTML", ".css": "CSS", ".scss": "SCSS",
    ".less": "LESS", ".xml": "XML", ".json": "JSON", ".yaml": "YAML", ".yml": "YAML", ".toml": "TOML",
    ".md": "Markdown", ".rst": "reStructuredText", ".ipynb": "Jupyter Notebook",
}
# Languages that count as source code when picking sample files.
NOT_SAMPLE_LANGS = {"HTML", "CSS", "SCSS", "LESS", "XML", "JSON", "YAML", "TOML", "Markdown", "reStructuredText",
                    "Jupyter Notebook", "SQL", "Terraform"}
# Prose, config and data formats: listed in the language table but not in the "code lines" total.
NOT_CODE_LANGS = {"Markdown", "reStructuredText", "JSON", "YAML", "TOML", "XML", "Plain Text", "Text", "License",
                  "CSV", "SVG", "gitignore", "INI", "Org", "AsciiDoc", "JSONL", "Jupyter Notebook",
                  "MDX", "Patch", "diff", "Rich Text Format", "Properties File", "Properties"}
TESTISH = re.compile(r"(?i)(^|/)(tests?|spec|specs|__tests__|testdata|test_data|fixtures?|examples?|samples?|docs?|mocks?)(/|$)|_test\.|\.test\.|\.spec\.|(^|/)test_")
SKIP_DIRS = {"node_modules", "vendor", "third_party", "third-party", "external", "dist", "build", "out", "target",
             "bin", "obj", ".git", "__pycache__", ".venv", "venv", "Pods", "generated", "gen", "coverage", ".next"}


def tracked_files(repo):
    out = git(repo, "ls-files", "-z")
    return [f for f in out.split("\0") if f]


def read_text(path, limit=2_000_000):
    """File text, or None for binary, unreadable or very large files."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def file_index(repo):
    """Per tracked file: language and line counts (the built-in count)."""
    rows = []
    for rel in tracked_files(repo):
        lang = EXT_LANG.get(os.path.splitext(rel)[1].lower())
        if not lang:
            continue
        text = read_text(repo / rel)
        if text is None:
            continue
        lines = text.splitlines()
        blank = sum(1 for l in lines if not l.strip())
        rows.append({"path": rel, "lang": lang, "lines": len(lines), "blank": blank, "bytes": len(text.encode("utf-8")),
                     "max_line": max((len(l) for l in lines), default=0)})
    return rows


# Why a file is left out of the hand-written total.
REASONS = {
    "third-party": "Third-party code (node_modules, vendor, Pods, WordPress core and similar)",
    "generated": "Generated, compiled or minified files",
    "data": "Data stored in source files (large fixtures, mocks, lookup tables)",
    "duplicate": "Copies of a file that was already counted",
    "excluded": "Left out with --not-ours",
}
# Folders that hold other people's code, wherever they are in the repository.
VENDOR_DIRS = {"node_modules", "bower_components", "jspm_packages", "web_modules", "vendor", "vendors", "third_party",
               "third-party", "thirdparty", "3rdparty", "pods", "carthage", "godeps", "site-packages", "dist-packages",
               ".venv", "venv", "virtualenv", ".yarn", ".pnpm", "wp-admin", "wp-includes", "tinymce", "ckeditor",
               "fckeditor", "phpmyadmin"}
GENERATED_DIRS = {"__generated__", "dist", ".next", ".nuxt", ".svelte-kit", "__pycache__", "htmlcov", "storybook-static",
                  ".dart_tool", "deriveddata"}
# Well-known libraries that people copy straight into a project.
VENDOR_FILES = re.compile(
    r"(?i)^(jquery([.-](ui|migrate|cookie|validate|easing|fancybox|mobile|form|history|masonry))*([.-]?\d[\w.]*)?(\.min|\.slim|\.custom)*\.(js|css)"
    r"|gradlew(\.bat)?|mvnw(\.cmd)?)$")
# These names are also used for people's own files, so they need a version, a .min or a library header to count as third-party.
LIBRARY_NAMES = re.compile(
    r"(?i)^((bootstrap|angular|angular-\w+|react|react-dom|vue|ember|backbone|underscore|lodash|moment|modernizr|require|d3|three|"
    r"handlebars|mustache|knockout|raphael|prototype|scriptaculous|mootools|select2|swiper|slick|normalize|font-?awesome|"
    r"html5shiv|respond|chart|highcharts|leaflet|socket\.io|swfobject|soundmanager2)"
    r"(?P<version>[.-]v?\d[\w.]*)?(?P<suffix>([.-](min|bundle|full|all|core|custom|development|production|slim|responsive|theme|src|dev))*)\.(js|css))$")
VENDOR_PATHS = re.compile(r"(^|/)(com/google/common|com/google/gson|org/apache/(commons|http)|com/squareup|okhttp3?|"
                          r"android/support|[^/]+\.(framework|xcframework))/")
GENERATED_FILES = re.compile(r"(?i)(\.min\.(js|css|mjs)|[.-]bundle\.(js|css)|\.chunk\.(js|css)|\.generated\.\w+|\.gen\.(go|ts|tsx|js|rs)|"
                             r"\.pb\.(go|cc|h|swift)|_pb2(_grpc)?\.pyi?|_pb\.(js|d\.ts)|\.(g|freezed|gr|mocks)\.dart|"
                             r"\.designer\.(cs|vb)|\.g\.(cs|i\.cs)|(^|/)R\.java|(^|/)BuildConfig\.java|(^|/)database\.types\.ts)$")
GENERATED_MARK = re.compile(r"(?i)(@generated\b|\bauto-?\s?generated\b|\b(this|the) (file|code|class) (is|was|has been) (automatically )?generated\b|"
                            r"\bgenerated (automatically )?by\b|\bcode generated .{0,80}do not (edit|modify))")
COMMENT_START = re.compile(r"^\s*(//|/\*|\*|#|<!--|--|;|\"\"\"|''')")
# A library banner such as "/*! Select2 4.0.3 | https://..." or "/** @license React v16.8".
LIBRARY_BANNER = re.compile(r"(?is)\A\s*(/\*!.{0,400}?\bv?\d+\.\d+|/\*\*?.{0,300}?@license\b.{0,200}?\bv?\d+\.\d+)")
# A line that is only a short literal, a bracket or `key: literal`. Longer strings are often written text, which counts as work.
DATA_LINE = re.compile(r"""^\s*(([\w$.-]+|"[^"]*"|'[^']*')\s*(:|=>)\s*)?("([^"\\]|\\.){0,80}"|'([^'\\]|\\.){0,80}'|-?[\d.][\w.]*|"""
                       r"""true|false|null|undefined|None|True|False|array\(|[\[{(])?\s*[\]\[{}(),;\s]*$""")
NUMBERS_LINE = re.compile(r"^[\s\d.,eE+\-\[\](){}\"']+$")
DATA_LANGS = {"JavaScript", "TypeScript", "Python", "PHP", "Ruby", "Java", "Kotlin", "Swift", "Go", "C#", "Dart"}


def data_share(lines):
    used = [l for l in lines if l.strip()]
    return sum(1 for l in used if len(l) < 5000 and (DATA_LINE.match(l) or NUMBERS_LINE.match(l))) / len(used) if used else 0


def wordpress_dirs(files):
    """Folders of WordPress installs, stock themes and plugins from wordpress.org (they ship a readme.txt with a 'Stable tag')."""
    roots, plugins = set(), set()
    for f in files:
        if f.endswith("wp-includes/version.php"):
            roots.add(f[:-len("wp-includes/version.php")])
        parts = f.split("/")
        if len(parts) >= 3 and parts[-3] == "plugins" and parts[-1].lower() == "readme.txt":
            plugins.add("/".join(parts[:-1]) + "/")
    return roots, plugins


def git_attributes(repo, files):
    """{path: reason or 'ours'} from linguist-vendored / linguist-generated in .gitattributes, which win over the rules here."""
    if not any(os.path.basename(f) == ".gitattributes" for f in files):
        return {}
    try:
        p = subprocess.run(["git", "-C", str(repo), "check-attr", "-z", "--stdin", "linguist-vendored", "linguist-generated"],
                           input="\0".join(files).encode("utf-8", "surrogateescape") + b"\0",
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    found = {}
    fields = p.stdout.decode("utf-8", "replace").split("\0")
    for path, attr, value in zip(fields[0::3], fields[1::3], fields[2::3]):
        if value in ("set", "true"):
            found[path] = "third-party" if attr == "linguist-vendored" else "generated"
        elif value in ("unset", "false"):
            found.setdefault(path, "ours")
    return found


def blob_ids(repo):
    """{path: git blob id} for tracked files, to spot copies without reading them."""
    ids = {}
    for entry in git(repo, "ls-files", "-s", "-z").split("\0"):
        meta, _, path = entry.partition("\t")
        if path:
            ids[path] = meta.split()[1]
    return ids


def classify(repo, rows, not_ours, seen_blobs):
    """{path: reason} for tracked files that are not hand-written code of this repository.

    seen_blobs is shared between repositories, so a file that was copied to several of them counts once.
    """
    files = tracked_files(repo)
    attrs = git_attributes(repo, files)
    wp_roots, wp_plugins = wordpress_dirs(files)
    for d in list(wp_plugins):
        readme = next((read_text(repo / (d + n)) for n in ("readme.txt", "README.txt", "Readme.txt") if (repo / (d + n)).is_file()), None)
        if not readme or "stable tag" not in readme.lower():
            wp_plugins.discard(d)
    # A Python virtual environment can have any name, but always holds pyvenv.cfg.
    venvs = tuple(f[:-len("pyvenv.cfg")] for f in files if f.endswith("/pyvenv.cfg"))
    by_path = {r["path"]: r for r in rows}

    def reason(rel):
        if any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel, g.rstrip("/") + "/*") for g in not_ours):
            return "excluded"
        if rel in attrs:
            return None if attrs[rel] == "ours" else attrs[rel]
        dirs, name = rel.lower().split("/")[:-1], os.path.basename(rel)
        if any(d in VENDOR_DIRS for d in dirs) or VENDOR_FILES.match(name) or VENDOR_PATHS.search(rel) or (venvs and rel.startswith(venvs)):
            return "third-party"
        for root in wp_roots:
            rest = rel[len(root):] if rel.startswith(root) else ""
            if rest and "/" not in rest and (re.match(r"wp-(?!config)[\w-]+\.php$", rest) or rest == "xmlrpc.php"):
                return "third-party"
        if any(rel.startswith(d) for d in wp_plugins) or re.search(r"(^|/)themes/twenty[a-z]+(-[a-z]+)?/", rel):
            return "third-party"
        if any(d in GENERATED_DIRS for d in dirs) or GENERATED_FILES.search(rel):
            return "generated"
        r = by_path.get(rel)
        if r is None:
            lang = EXT_LANG.get(os.path.splitext(rel)[1].lower())
            try:  # source files over the read limit are machine-made
                return "generated" if lang and lang not in NOT_CODE_LANGS and (repo / rel).stat().st_size > 2_000_000 else None
            except OSError:
                return None
        if r["lang"] in NOT_CODE_LANGS:
            return None
        text = read_text(repo / rel) or ""
        lines = text.splitlines()
        if r["lang"] in ("JavaScript", "CSS"):
            m = LIBRARY_NAMES.match(name)
            known = m and (m.group("version") or ".min" in m.group("suffix") or re.search(r"\bv?\d+\.\d+", text[:600]))
            if known or LIBRARY_BANNER.match(text[:1500]):
                return "third-party"
            if len(text) > 5000 and len(text) / max(len(lines), 1) > 200:  # minified
                return "generated"
        if any(COMMENT_START.match(l) and GENERATED_MARK.search(l) for l in lines[:15]):
            return "generated"
        if r["lang"] in DATA_LANGS and len(lines) >= 1000 and data_share(lines) >= 0.85:
            return "data"
        return None

    ids, out = blob_ids(repo), {}
    for rel in files:
        why = reason(rel)
        blob = ids.get(rel)
        if why is None and by_path.get(rel, {}).get("lines", 0) >= 10:  # very short files are often alike by chance
            if blob in seen_blobs:
                why = "duplicate"
            else:
                seen_blobs.add(blob)
        if why:
            out[rel] = why
    return out


# The counters below return {path: (language, code, comment, blank)} or None.


def loc_builtin(rows):
    return {r["path"]: (r["lang"], r["lines"] - r["blank"], None, r["blank"]) for r in rows}


def rel_path(p):
    return os.path.normpath(p).replace(os.sep, "/")


def loc_scc(repo):
    code, out, err = run(["scc", "--by-file", "--format", "json", "--no-cocomo", "--no-complexity", "."], cwd=str(repo))
    if code != 0:
        return None
    return {rel_path(f["Location"]): (x["Name"], f["Code"], f["Comment"], f["Blank"])
            for x in json.loads(out) for f in x["Files"]}


def loc_cloc(repo):
    # --skip-uniqueness: copies are handled in classify(), the same way for every counter.
    code, out, err = run(["cloc", "--json", "--quiet", "--by-file", "--skip-uniqueness", "--vcs=git", "."], cwd=str(repo))
    if code != 0 or not out.strip():
        return None
    return {rel_path(p): (v["language"], v["code"], v["comment"], v["blank"])
            for p, v in json.loads(out).items() if p not in ("header", "SUM")}


def loc_tokei(repo):
    code, out, err = run(["tokei", "--files", "--output", "json", "."], cwd=str(repo))
    if code != 0:
        return None
    return {rel_path(f["name"]): (k, f["stats"]["code"], f["stats"]["comments"], f["stats"]["blanks"])
            for k, v in json.loads(out).items() if k != "Total" for f in v.get("reports", [])}


def add_missing_languages(tool, per_file, rows):
    """Adds the built-in count for languages the counter doesn't know (scc has no AL), which it leaves out without a word."""
    known = {r["lang"] for r in rows if r["path"] in per_file}
    extra = [r for r in rows if r["lang"] not in known and r["lang"] not in NOT_CODE_LANGS and r["lines"] > r["blank"]]
    if not extra:
        return tool, per_file
    names = ", ".join(sorted({r["lang"] for r in extra}))
    return "%s (%s: built-in, non-blank lines)" % (tool, names), dict(per_file, **loc_builtin(extra))


def lines_of_code(repo, rows, prefer):
    order = [prefer] if prefer else ["scc", "cloc", "tokei"]
    funcs = {"scc": loc_scc, "cloc": loc_cloc, "tokei": loc_tokei}
    tracked = set(tracked_files(repo))
    for tool in order:
        if tool in funcs and have(tool):
            try:
                res = funcs[tool](repo)
            except (ValueError, KeyError, TypeError):
                res = None
            # Only files that are in git: a local node_modules or build folder is not part of the repository.
            res = {p: v for p, v in (res or {}).items() if p in tracked}
            if res or not rows:
                return add_missing_languages(tool, res, rows)
    return "built-in (non-blank lines; comments not separated)", loc_builtin(rows)


def summarize_loc(per_file, reasons):
    """Languages of the hand-written files, and what was left out: by reason and by folder."""
    langs, left_out, folders = {}, {}, Counter()
    for path, (lang, code, comment, blank) in per_file.items():
        why = reasons.get(path)
        if why:
            if lang not in NOT_CODE_LANGS:
                e = left_out.setdefault(why, {"files": 0, "code": 0})
                e["files"] += 1
                e["code"] += code
                folders[(why, shown_folder(path))] += code
            continue
        l = langs.setdefault(lang, {"files": 0, "code": 0, "comment": 0, "blank": 0})
        l["files"] += 1
        l["code"] += code
        l["blank"] += blank
        l["comment"] = None if comment is None or l["comment"] is None else l["comment"] + comment
    top = [{"folder": f, "reason": why, "code": n} for (why, f), n in folders.most_common(8) if n]
    return langs, dict(sorted(left_out.items(), key=lambda kv: -kv[1]["code"])), top


def shown_folder(path):
    """The vendored or generated folder a file is in, else its first two folders."""
    parts = path.split("/")
    for i, d in enumerate(parts[:-1]):
        if d.lower() in VENDOR_DIRS or d.lower() in GENERATED_DIRS:
            return "/".join(parts[:i + 1])
    return "/".join(parts[:-1][:2]) or "(top folder)"


def remote_key(repo):
    """The same for git@host:a/b.git and https://host/a/b, or None."""
    url = git(repo, "remote", "get-url", "origin").strip().lower()
    m = re.match(r"^(?:[a-z+]+://)?(?:[^@/]+@)?([^:/]+)(?::\d+)?[:/]+(.+?)(?:\.git)?/?$", url) if url else None
    return "%s/%s" % m.groups() if m else None


# --------------------------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------------------------

SECRET_PATTERNS = [
    ("private-key", r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY"),
    ("aws-access-key-id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("github-token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{60,}\b"),
    ("gitlab-token", r"\bglpat-[A-Za-z0-9_\-]{20,}\b"),
    ("slack-token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    ("slack-webhook", r"https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,}"),
    ("stripe-key", r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b"),
    ("google-api-key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("openai-key", r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}\b"),
    ("anthropic-key", r"\bsk-ant-[A-Za-z0-9_\-]{32,}\b"),
    ("sendgrid-key", r"\bSG\.[A-Za-z0-9_\-]{22}\.[A-Za-z0-9_\-]{43}\b"),
    ("jwt", r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    ("url-with-password", r"\b[a-z][a-z0-9+.\-]*://[^/\s:@'\"]{1,64}:[^/\s@'\"]{3,64}@[^\s'\"]+"),
    ("generic-secret-assignment",
     r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)\b"
     r"\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
]
SECRET_RES = [(name, re.compile(rx)) for name, rx in SECRET_PATTERNS]
PLACEHOLDER = re.compile(r"(?i)(example|placeholder|changeme|change_me|your[_-]|xxxx|dummy|sample|redacted|<|\$\{|\{\{|\[\^|"
                         r"process\.env|os\.environ|getenv|://user:pass(word)?@|:\*+@|\.\.\.)")

SENSITIVE_NAMES = [".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*",
                   "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.ppk", "credentials*", "*secret*", ".npmrc", ".pypirc",
                   ".netrc", ".htpasswd", "*.tfstate", "*.tfvars", "service-account*.json", "*.kdbx"]
SAFE_NAMES = [".env.example", ".env.sample", ".env.template", ".env.dist", "*.example", "*.sample", "*.template"]


def sensitive_name(rel):
    name = os.path.basename(rel).lower()
    if os.path.splitext(name)[1] in (".md", ".rst", ".txt", ".html", ".adoc"):  # e.g. a guide about secrets
        return False
    if any(fnmatch.fnmatch(name, p) for p in SAFE_NAMES):
        return False
    return any(fnmatch.fnmatch(name, p) for p in SENSITIVE_NAMES)


def scan_text(text):
    """[(rule, line number)] for likely secrets in a text. Values are never returned."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if len(line) > 2000:
            continue
        for name, rx in SECRET_RES:
            m = rx.search(line)
            if m and not (name in ("generic-secret-assignment", "url-with-password") and PLACEHOLDER.search(m.group(0))):
                hits.append((name, n))
                break
    return hits


def secrets_builtin(repo):
    findings = []
    for rel in tracked_files(repo):
        if sensitive_name(rel):
            findings.append({"rule": "sensitive-file", "file": rel, "line": None, "commit": None, "in_current_files": True})
        text = read_text(repo / rel)
        if text is None:
            continue
        for rule, line in scan_text(text):
            findings.append({"rule": rule, "file": rel, "line": line, "commit": None, "in_current_files": True})
    # Sensitive files that were committed at some point and later deleted.
    current = set(tracked_files(repo))
    for rel in set(git(repo, "log", "--all", "--diff-filter=A", "--name-only", "--format=").splitlines()):
        if rel and rel not in current and sensitive_name(rel):
            findings.append({"rule": "sensitive-file-in-history", "file": rel, "line": None, "commit": None,
                             "in_current_files": False})
    return findings


def secrets_gitleaks(repo):
    """Full-history scan. Secret values are redacted by gitleaks and dropped here."""
    fd, report = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        base = ["--report-format", "json", "--report-path", report, "--redact", "--no-banner", "--exit-code", "0"]
        code, _, err = run(["gitleaks", "git"] + base + [str(repo)], timeout=7200)
        if code != 0:  # gitleaks before 8.19 has no `git` subcommand
            code, _, err = run(["gitleaks", "detect", "--source", str(repo)] + base, timeout=7200)
        if code != 0:
            return None
        with open(report, encoding="utf-8") as f:
            raw = json.load(f) or []
    except (OSError, ValueError):
        return None
    finally:
        try:
            os.remove(report)
        except OSError:
            pass
    current = set(tracked_files(repo))
    findings, seen = [], set()
    for x in raw:
        key = (x.get("RuleID"), x.get("File"), x.get("StartLine"))
        if key in seen:
            continue
        seen.add(key)
        findings.append({"rule": x.get("RuleID"), "file": x.get("File"), "line": x.get("StartLine"),
                         "commit": (x.get("Commit") or "")[:10] or None, "in_current_files": x.get("File") in current})
    # gitleaks finds values, not files: add tracked .env / key files too.
    findings += [{"rule": "sensitive-file", "file": rel, "line": None, "commit": None, "in_current_files": True}
                 for rel in current if sensitive_name(rel)]
    return findings


def secrets(repo, use_gitleaks):
    tool, res = None, None
    if use_gitleaks and have("gitleaks"):
        res = secrets_gitleaks(repo)
        tool = "gitleaks (full history)"
    if res is None:
        tool, res = "built-in (current files, plus .env/key files ever committed)", secrets_builtin(repo)
    for f in res:  # test data and docs often hold dummy keys on purpose
        f["likely_test_or_docs"] = bool(TESTISH.search(f["file"] or ""))
    return tool, res


# --------------------------------------------------------------------------------------------
# Sample files
# --------------------------------------------------------------------------------------------


def pick_sample(repo, rows, flagged, n, excludes, left_out=()):
    """A few mid-sized source files from the main languages, spread over folders. Skips anything sensitive."""
    def ok(r):
        p = r["path"]
        parts = p.split("/")
        low = p.lower()
        return (
            r["lang"] not in NOT_SAMPLE_LANGS and p not in left_out
            and 40 <= r["lines"] <= 600 and r["bytes"] <= 60_000 and r["max_line"] <= 400
            and not any(d in SKIP_DIRS for d in parts[:-1])
            and ".min." not in low and "generated" not in low and "fixture" not in low
            and not any(w in os.path.basename(low) for w in ("secret", "credential", "password", "token", ".env", "key"))
            and not any(w in part for part in low.split("/") for w in ("config", "settings", "secret", "credential"))
            and not sensitive_name(p) and p not in flagged
            and not any(fnmatch.fnmatch(p, pat) or fnmatch.fnmatch(os.path.basename(p), pat) for pat in excludes)
        )

    candidates = [r for r in rows if ok(r)]
    if not candidates or n <= 0:
        return []
    by_lang = defaultdict(list)
    for r in candidates:
        by_lang[r["lang"]].append(r)
    weight = Counter()
    for r in rows:
        if r["path"] not in left_out:
            weight[r["lang"]] += r["lines"]
    langs = sorted(by_lang, key=lambda l: -weight[l])[:4]
    # Slots per language in proportion to its share of the code, at least one each.
    share = sum(weight[l] for l in langs) or 1
    slots = {l: max(1, round(n * weight[l] / share)) for l in langs}
    while sum(slots.values()) > n:
        smallest = min((l for l in langs if slots[l] > 0), key=lambda l: (slots[l] > 1, weight[l]))
        slots[smallest] -= 1
    for l in langs:  # main code before tests, then closest to the language's median size
        files = sorted(by_lang[l], key=lambda r: r["lines"])
        med = files[len(files) // 2]["lines"]
        by_lang[l] = sorted(files, key=lambda r: (bool(TESTISH.search(r["path"])), abs(r["lines"] - med)))
    picked, dirs, bases, hashes = [], Counter(), Counter(), set()
    for l in langs:
        pool, got = by_lang[l], 0
        while got < slots[l] and pool:
            # Prefer a folder we have not used yet.
            # Prefer a file name and a folder we have not used yet, so the sample shows more of the codebase.
            best = min(range(min(len(pool), 25)),
                       key=lambda i: (bases[os.path.basename(pool[i]["path"]).lower()], dirs[os.path.dirname(pool[i]["path"])]))
            r = pool.pop(best)
            text = read_text(repo / r["path"])
            if text is None or scan_text(text):  # always double-check, whatever scanner was used
                continue
            digest = hash(text.strip())
            if digest in hashes:  # the same file copied to two places
                continue
            hashes.add(digest)
            bases[os.path.basename(r["path"]).lower()] += 1
            dirs[os.path.dirname(r["path"])] += 1
            picked.append(r)
            got += 1
    for readme in ("README.md", "README.rst", "README.txt", "README"):
        if (repo / readme).is_file() and readme not in flagged:
            text = read_text(repo / readme, 200_000)
            if text and not scan_text(text):
                picked.append({"path": readme, "lang": "Documentation", "lines": len(text.splitlines())})
            break
    return picked


# --------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------


def fmt(n):
    return "-" if n is None else "{:,}".format(n)


def write_markdown(report, path):
    t = report["totals"]
    L = []
    L.append("# Repository report")
    L.append("")
    L.append("Made with viden_analyze.py %s on %s. Nothing was uploaded by the tool." % (report["tool_version"], report["generated"]))
    L.append("")
    L.append("## Summary")
    L.append("")
    L.append("| | |")
    L.append("|---|---|")
    L.append("| Repositories | %s |" % fmt(t["repositories"]))
    L.append("| Lines of code, hand-written | **%s** |" % fmt(t["code_lines"]))
    L.append("| Lines of code, everything in git | %s |" % fmt(t["code_lines_all"]))
    L.append("| Commits (all branches) | %s |" % fmt(t["commits_all_branches"]))
    L.append("| Merge commits (all branches) | %s |" % fmt(t["merge_commits_all_branches"]))
    L.append("| Pull/merge requests: total | %s |" % fmt(t["review_requests_total"]))
    L.append("| Pull/merge requests: merged | %s |" % fmt(t["review_requests_merged"]))
    L.append("| Contributors (unique across repos) | %s |" % fmt(t["contributors"]))
    L.append("| History | %s to %s |" % (t["first_commit"] or "-", t["last_commit"] or "-"))
    L.append("| Possible secrets flagged | %s (%s outside test and docs folders) |" % (fmt(t["secret_findings"]), fmt(t["secret_findings_outside_tests_and_docs"])))
    L.append("")
    if t["review_requests_unavailable"]:
        L.append("Pull/merge request totals leave out %d repositories that could not be counted (see below)." % t["review_requests_unavailable"])
        L.append("")
    if report["skipped_duplicate_repositories"]:
        L.append("Counted once, because two folders are clones of the same remote: %s." % ", ".join(
            "%s (same as %s)" % (d["path"], d["same_as"]) for d in report["skipped_duplicate_repositories"]))
        L.append("")
    if t["code_lines_left_out"]:
        L.append("## Left out of the hand-written total")
        L.append("")
        L.append("| Reason | Files | Code lines |")
        L.append("|---|---:|---:|")
        for why, v in t["code_lines_left_out"].items():
            L.append("| %s | %s | %s |" % (REASONS[why], fmt(v["files"]), fmt(v["code"])))
        L.append("")
        L.append("The largest folders are listed per repository below. These are rules of thumb. If one is wrong, set "
                 "`linguist-vendored` or `linguist-generated` in .gitattributes, or use `--not-ours`.")
        L.append("")
    L.append("## Hand-written code by language")
    L.append("")
    L.append("| Language | Files | Code | Comments | Blank |")
    L.append("|---|---:|---:|---:|---:|")
    for lang, v in report["languages"].items():
        L.append("| %s | %s | %s | %s | %s |" % (lang, fmt(v["files"]), fmt(v["code"]), fmt(v["comment"]), fmt(v["blank"])))
    L.append("")
    L.append("## Repositories")
    L.append("")
    L.append("| Repository | Hand-written lines | All lines | Commits | Merges | PRs/MRs (merged) | Contributors | First | Last |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---|---|")
    for r in report["repositories"]:
        g, rr = r["git"], r.get("pull_or_merge_requests") or {}
        prs = "%s (%s)" % (fmt(rr.get("total")), fmt(rr.get("merged"))) if "total" in rr else "n/a"
        L.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["name"], fmt(r["code_lines"]), fmt(r["code_lines_all"]), fmt(g["commits_all_branches"]), fmt(g["merge_commits_all_branches"]), prs,
            fmt(g["contributors"]), g["first_commit"] or "-", g["last_commit"] or "-"))
    L.append("")
    for r in report["repositories"]:
        g, rr = r["git"], r.get("pull_or_merge_requests")
        L.append("### %s" % r["name"])
        L.append("")
        L.append("- Remote: %s" % (r["remote"] or "none"))
        L.append("- Current branch %s: %s commits, %s merge commits" % (g["current_branch"], fmt(g["commits_current_branch"]), fmt(g["merge_commits_current_branch"])))
        L.append("- Branches: %s, tags: %s" % (fmt(g["branches"]), fmt(g["tags"])))
        L.append("- Contributors active in the last 12 months: %s" % fmt(g["contributors_active_last_12_months"]))
        L.append("- Contributor email domains: %s" % ", ".join("%s (%d)" % kv for kv in list(g["contributor_email_domains"].items())[:10]))
        L.append("- Commits per year: %s" % ", ".join("%s: %s" % (y, fmt(n)) for y, n in g["commits_per_year"].items()))
        if rr is None:
            L.append("- Pull/merge requests: not counted (--offline)")
        elif "error" in rr:
            L.append("- Pull/merge requests: not counted: %s" % rr["error"])
        else:
            L.append("- Pull/merge requests (%s, via %s): %s total, %s merged, %s open, %s closed without merging" % (
                rr["platform"], rr["via"], fmt(rr.get("total")), fmt(rr.get("merged")), fmt(rr.get("open")), fmt(rr.get("closed_unmerged"))))
        if g["shallow_clone"]:
            L.append("- **Shallow clone:** commit counts are incomplete. Run `git fetch --unshallow` and run the tool again.")
        L.append("- Lines of code counted with: %s" % r["loc_tool"])
        if r["left_out_folders"]:
            L.append("- Largest folders left out: %s" % ", ".join(
                "%s (%s, %s)" % (f["folder"], fmt(f["code"]), f["reason"]) for f in r["left_out_folders"]))
        L.append("")
    L.append("## Possible secrets")
    L.append("")
    if not t["secret_findings"]:
        L.append("None found.")
    else:
        L.append("Values are never shown. Check each one: it may be a test value. If a real key or password was ever committed, "
                 "rotate it, because it stays in the git history even after the file is changed.")
        L.append("")
        L.append("| Repository | Rule | File | Line | Commit | Still in current files | Test or docs path |")
        L.append("|---|---|---|---:|---|---|---|")
        for r in report["repositories"]:
            for f in r["secrets"]["findings"]:
                L.append("| %s | %s | %s | %s | %s | %s | %s |" % (r["name"], f["rule"], f["file"], f["line"] or "", f["commit"] or "",
                                                              "yes" if f["in_current_files"] else "no",
                                                              "yes" if f["likely_test_or_docs"] else ""))
    L.append("")
    if report.get("sample"):
        s = report["sample"]
        L.append("## Sample files (%s)" % s["zip"])
        L.append("")
        L.append("Files with possible secrets, .env and key files, config and settings files, vendored and generated code are left out. "
                 "Developer names and email addresses from the git history are replaced (Developer 1, developer1@example.invalid); "
                 "company names in copyright lines are not. Please look through the zip before sending it.")
        L.append("")
        for f in s["files"]:
            L.append("- %s (%s, %s lines)" % (f["path"], f["lang"], fmt(f["lines"])))
        L.append("")
    L.append("## Fingerprint")
    L.append("")
    L.append("Report fingerprint: `%s`" % report["fingerprint"])
    L.append("")
    L.append("Each repository's git history is identified by a hash over all its commit ids (no code or names). "
             "When the code is delivered, the tool is run on it again and must give the same values. "
             "Editing numbers in report.json by hand breaks the fingerprint, so upload the file as the tool wrote it.")
    L.append("")
    L.append("## How this was measured")
    L.append("")
    for k, v in report["tools"].items():
        L.append("- %s: %s" % (k, v))
    L.append("- Commits count every commit reachable from any local or remote-tracking branch or tag, so fetch first.")
    L.append("- Merge commits undercount merged work where pull requests are squashed or rebased; the merged PR/MR count from GitHub/GitLab is the better number.")
    L.append("- Hand-written lines leave out third-party libraries, generated and minified files, large data files and repeated copies of a file. "
             "They are found by folder name, file name, file header and content, so treat the total as a close estimate.")
    L.append("- Lines of code count source files that are in git only; Markdown, JSON, YAML, TOML and similar formats are in the language table but not in the total.")
    L.append("- Contributors are unique author emails (after .mailmap). One person with two emails counts twice.")
    L.append("")
    path.write_text("\n".join(L), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(
        description="Make a repository report (commits, PRs/MRs, lines of code, contributors, secrets) and a sample zip. Nothing is uploaded.")
    ap.add_argument("paths", nargs="*", help="git repositories, or folders that contain them (searched 3 levels deep)")
    ap.add_argument("--github", action="append", default=[], metavar="OWNER", help="clone every repo of this GitHub org or user (repeatable)")
    ap.add_argument("--gitlab", action="append", default=[], metavar="GROUP", help="clone every project of this GitLab group or user (repeatable)")
    ap.add_argument("--gitlab-host", action="append", default=[], metavar="HOST", help="self-hosted GitLab host name (default gitlab.com)")
    ap.add_argument("--clone-dir", default="viden-clones", help="where --github/--gitlab clones go (default ./viden-clones)")
    ap.add_argument("--out", default=None, help="output folder (default ./viden-report-YYYY-MM-DD)")
    ap.add_argument("--offline", action="store_true", help="no network at all: skip PR/MR counts and cloning")
    ap.add_argument("--no-sample", action="store_true", help="do not make the sample zip")
    ap.add_argument("--sample-files", type=int, default=8, help="sample files per repository (default 8)")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="never put matching files in the sample, e.g. 'src/billing/*' (repeatable)")
    ap.add_argument("--not-ours", action="append", default=[], metavar="GLOB",
                    help="files or folders that are not your own code, left out of the hand-written total, e.g. 'lib/*' (repeatable)")
    ap.add_argument("--names", action="store_true", help="list contributor names and emails in the report (off by default)")
    ap.add_argument("--loc-tool", choices=["scc", "cloc", "tokei", "builtin"], help="force one line counter")
    ap.add_argument("--no-gitleaks", action="store_true", help="use the built-in secret check even if gitleaks is installed")
    ap.add_argument("--version", action="version", version="viden_analyze " + VERSION)
    a = ap.parse_args()

    if not have("git"):
        sys.exit("git is not installed or not on PATH.")
    if a.offline and (a.github or a.gitlab):
        sys.exit("--github/--gitlab need the network; remove --offline or pass local paths.")

    repos = []
    if a.github or a.gitlab:
        items = []
        for owner in a.github:
            log("Listing GitHub repos of %s" % owner)
            items += list_github(owner)
        for group in a.gitlab:
            host = a.gitlab_host[0] if a.gitlab_host else "gitlab.com"
            log("Listing GitLab projects of %s on %s" % (group, host))
            items += list_gitlab(group, host)
        log("Found %d repositories" % len(items))
        repos += clone_all(items, Path(a.clone_dir).resolve())
    if a.paths:
        repos += discover(a.paths)
    elif not repos:
        repos = discover(["."])
    seen, remotes, skipped = [], {}, []
    for r in repos:
        if r in seen:
            continue
        key = remote_key(r)
        if key in remotes:  # two clones of one repository
            log("  skipped %s: same remote as %s" % (r, remotes[key]))
            skipped.append({"path": str(r), "same_as": str(remotes[key])})
            continue
        if key:
            remotes[key] = r
        seen.append(r)
    repos = seen
    if not repos:
        zips = [z for p in (a.paths or ["."]) for z in Path(p).expanduser().glob("**/*.zip")][:20]
        hint = ""
        if zips:
            hint = ("\nFound %d zip file(s), e.g. %s. If they hold repositories, unzip them first "
                    "(each should contain a .git folder) and run the tool on the unzipped folder." % (len(zips), zips[0].name))
        sys.exit("No git repositories found. Pass the folder of a clone, or a folder that contains clones." + hint)

    out = Path(a.out or "viden-report-%s" % dt.date.today().isoformat()).resolve()
    out.mkdir(parents=True, exist_ok=True)
    gitlab_hosts = set(h.lower() for h in a.gitlab_host)
    loc_pref = None if a.loc_tool in (None, "builtin") else a.loc_tool
    names_used, seen_blobs = Counter(), set()

    results, all_authors, lang_totals, sample_rows, identities = [], set(), {}, [], set()
    for i, repo in enumerate(repos, 1):
        name = repo.name
        names_used[name] += 1
        if names_used[name] > 1:
            name = "%s-%d" % (name, names_used[name])
        log("[%d/%d] %s" % (i, len(repos), repo))
        log("  git history")
        g = git_stats(repo, a.names)
        all_authors.update(g.pop("_author_keys"))
        identities.update(g.pop("_identities"))
        log("  lines of code")
        rows = file_index(repo)
        if a.loc_tool == "builtin":
            loc_tool, per_file = "built-in (non-blank lines; comments not separated)", loc_builtin(rows)
        else:
            loc_tool, per_file = lines_of_code(repo, rows, loc_pref)
        reasons = classify(repo, rows, a.not_ours, seen_blobs)
        langs, left_out, left_out_folders = summarize_loc(per_file, reasons)
        langs = dict(sorted(langs.items(), key=lambda kv: -kv[1]["code"]))
        for lang, v in langs.items():
            tot = lang_totals.setdefault(lang, {"files": 0, "code": 0, "comment": 0, "blank": 0})
            for k in ("files", "code", "blank"):
                tot[k] += v[k] or 0
            tot["comment"] = None if (tot["comment"] is None or v["comment"] is None) else tot["comment"] + v["comment"]
        log("  secrets")
        sec_tool, findings = secrets(repo, not a.no_gitleaks)
        if not a.offline:
            log("  pull/merge requests")
        rr = review_requests(repo, gitlab_hosts, a.offline)
        sample = []
        if not a.no_sample:
            flagged = set(f["file"] for f in findings)
            sample = pick_sample(repo, rows, flagged, a.sample_files, a.exclude, reasons)
            sample_rows += [(name, repo, s) for s in sample]
        results.append({
            "name": name,
            "path": str(repo),
            "remote": git(repo, "remote", "get-url", "origin").strip() or None,
            "code_lines": sum(v["code"] for k, v in langs.items() if k not in NOT_CODE_LANGS),
            "code_lines_all": sum(v[1] for v in per_file.values() if v[0] not in NOT_CODE_LANGS),
            "code_lines_left_out": left_out,
            "left_out_folders": left_out_folders,
            "loc_tool": loc_tool,
            "languages": langs,
            "git": g,
            "fingerprint": history_fingerprint(repo),
            "pull_or_merge_requests": rr,
            "secrets": {"tool": sec_tool, "count": len(findings), "findings": findings},
        })

    def total(key):
        return sum(r["git"][key] for r in results)

    counted = [r["pull_or_merge_requests"] for r in results if r["pull_or_merge_requests"] and "total" in r["pull_or_merge_requests"]]
    firsts = [r["git"]["first_commit"] for r in results if r["git"]["first_commit"]]
    lasts = [r["git"]["last_commit"] for r in results if r["git"]["last_commit"]]
    left_out_total = {}
    for r in results:
        for why, v in r["code_lines_left_out"].items():
            e = left_out_total.setdefault(why, {"files": 0, "code": 0})
            e["files"] += v["files"]
            e["code"] += v["code"]
    report = {
        "tool": "viden_analyze.py",
        "tool_version": VERSION,
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "totals": {
            "repositories": len(results),
            "code_lines": sum(r["code_lines"] for r in results),
            "code_lines_all": sum(r["code_lines_all"] for r in results),
            "code_lines_left_out": dict(sorted(left_out_total.items(), key=lambda kv: -kv[1]["code"])),
            "commits_all_branches": total("commits_all_branches"),
            "merge_commits_all_branches": total("merge_commits_all_branches"),
            "review_requests_total": sum(c.get("total") or 0 for c in counted) if counted else None,
            "review_requests_merged": sum(c.get("merged") or 0 for c in counted) if counted else None,
            "review_requests_unavailable": len(results) - len(counted),
            "contributors": len(all_authors),
            "first_commit": min(firsts) if firsts else None,
            "last_commit": max(lasts) if lasts else None,
            "secret_findings": sum(r["secrets"]["count"] for r in results),
            "secret_findings_outside_tests_and_docs": sum(1 for r in results for f in r["secrets"]["findings"] if not f["likely_test_or_docs"]),
        },
        "languages": dict(sorted(lang_totals.items(), key=lambda kv: -kv[1]["code"])),
        "repositories": results,
        "skipped_duplicate_repositories": skipped,
        "tools": {
            "git": tool_version("git"),
            "lines of code": ", ".join(sorted(set(r["loc_tool"] for r in results))),
            "secrets": ", ".join(sorted(set(r["secrets"]["tool"] for r in results))),
            "pull/merge requests": "skipped (--offline)" if a.offline else "GitHub search API / GitLab merge requests API",
        },
    }

    if sample_rows:
        zpath = out / "viden-sample.zip"
        pseudo = pseudonymiser(sorted(identities))
        # Fixed timestamps, so the same files always give the same zip and the same hash.
        stamp = (2020, 1, 1, 0, 0, 0)
        written = []
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            manifest = ["Sample files picked by viden_analyze.py %s. Developer names and email addresses are replaced "
                        "with Developer 1, developer1@example.invalid and so on. Review before sending." % VERSION, ""]
            for name, repo, s in sample_rows:
                text = read_text(repo / s["path"])
                if text is None:
                    continue
                z.writestr(zipfile.ZipInfo("%s/%s" % (name, s["path"]), stamp), pseudo(text), zipfile.ZIP_DEFLATED)
                manifest.append("%s/%s  (%s, %d lines)" % (name, s["path"], s["lang"], s["lines"]))
                written.append((name, s))
            z.writestr(zipfile.ZipInfo("MANIFEST.txt", stamp), "\n".join(manifest) + "\n", zipfile.ZIP_DEFLATED)
        report["sample"] = {"zip": zpath.name, "pseudonymised": True,
                            "sha256": hashlib.sha256(zpath.read_bytes()).hexdigest(),
                            "files": [{"path": "%s/%s" % (n, s["path"]), "lang": s["lang"], "lines": s["lines"]} for n, s in written]}

    report["fingerprint"] = report_fingerprint(report)

    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    write_markdown(report, out / "report.md")

    t = report["totals"]
    log("")
    log("Done. %d repositories, %s hand-written lines of code (%s including libraries, generated files and copies), "
        "%s commits, %s contributors, %s to %s." % (
        t["repositories"], fmt(t["code_lines"]), fmt(t["code_lines_all"]), fmt(t["commits_all_branches"]), fmt(t["contributors"]),
        t["first_commit"] or "-", t["last_commit"] or "-"))
    if t["review_requests_total"] is not None:
        log("Pull/merge requests: %s total, %s merged." % (fmt(t["review_requests_total"]), fmt(t["review_requests_merged"])))
    if t["secret_findings"]:
        log("Possible secrets: %d. See the table in report.md (values are not shown)." % t["secret_findings"])
    log("")
    log("Files written to %s:" % out)
    for f in ("report.md", "report.json", "viden-sample.zip"):
        if (out / f).exists():
            log("  %s" % f)
    log("")
    log("Nothing has been uploaded. Read the report and look through the zip, then email them to %s." % CONTACT)


if __name__ == "__main__":
    main()
