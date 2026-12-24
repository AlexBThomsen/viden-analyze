# viden_analyze.py: a repository report for licensing your code

One Python file you run on your own computer. It looks at your git repositories and writes:

- `report.md`: a readable summary
- `report.json`: the same numbers, machine readable
- `viden-sample.zip`: a few representative source files (optional), with developer names and email addresses replaced

**Nothing is uploaded.** You read the files and email them to team@viden-labs.com yourself, if you are happy with them.
On viden-labs.com you can instead attach `report.json` to a codebase in your inventory and upload `viden-sample.zip` as its sample: a codebase needs both before buyers see it.

## What it measures

Per repository and in total:

- commits, merge commits, first and last commit date, commits per year
- pull requests (GitHub) and merge requests (GitLab): total, merged, open
- hand-written lines of code by language, with libraries, generated files and copies counted separately
- number of contributors, and the email domains they commit from (names only with `--names`)
- possible secrets (API keys, passwords, private keys, committed `.env` files), shown as file and line, never the value

It reuses standard open-source tools when you have them installed, and falls back to a built-in count when you do not:

| Job | Uses if installed | Otherwise |
|---|---|---|
| Lines of code | [scc](https://github.com/boyter/scc), [cloc](https://github.com/AlDanial/cloc) or [tokei](https://github.com/XAMPPRocky/tokei) | non-blank lines per file type |
| Secrets | [gitleaks](https://github.com/gitleaks/gitleaks) (scans the full history) | pattern check of current files, plus `.env` and key files ever committed |
| Pull / merge requests | [gh](https://cli.github.com) / [glab](https://gitlab.com/gitlab-org/cli) when signed in, or `GITHUB_TOKEN` / `GITLAB_TOKEN` | public API (public repos only) |

If scc, cloc or tokei doesn't know a language in the repository, such as AL (Microsoft Dynamics 365 Business Central) in scc, that language gets the built-in count and the report says so.

Installing scc and gitleaks is optional but gives better numbers. On a Mac: `brew install scc gitleaks gh glab`.

## What counts as hand-written

The report gives two totals: **hand-written** lines, and **everything in git**. The difference is listed by reason, with the largest folders per repository, so you can check it.

| Left out of the hand-written total | How it is found |
|---|---|
| Third-party code | folders such as `node_modules`, `vendor`, `Pods`, `Carthage`, `venv`; WordPress core, stock themes and wordpress.org plugins; copied-in libraries such as `jquery-1.11.3.js` |
| Generated and minified files | `dist`, `*.min.js`, `*.pb.go`, "do not edit" headers, very long lines |
| Data in source files | 1,000 lines or more, at least 85% plain values |
| Copies | a file with exactly the same content as one already counted, also across repositories |

Only files that are in git are counted, and two clones of the same remote count once. Markdown, JSON, XML and similar formats are in the language table but not in either total.

These are rules of thumb, so treat the total as a close estimate. They can miss a library that was copied into a folder with an ordinary name. To correct a result, use `--not-ours 'lib/*'`, or set `linguist-vendored` / `linguist-generated` (or `-linguist-vendored` for your own code) in `.gitattributes`.

Version 1.0.0 counted every file, so its totals can be far too high for repositories with committed libraries.

## Run it

You need Python 3.8 or newer and git. No packages to install.

```sh
git clone https://github.com/AlexBThomsen/viden-analyze && cd viden-analyze
# or just the file: curl -O https://raw.githubusercontent.com/AlexBThomsen/viden-analyze/main/viden_analyze.py
python3 viden_analyze.py ~/code/my-repo            # one repository
python3 viden_analyze.py ~/code                    # every git repository found under ~/code
```

The report goes to `./viden-report-<date>/`.

Clone everything from GitHub and GitLab first, then report on it:

```sh
python3 viden_analyze.py --github my-org --gitlab my-group --clone-dir ./clones
python3 viden_analyze.py --gitlab my-group --gitlab-host gitlab.mycompany.com
```

Useful options:

| Option | What it does |
|---|---|
| `--offline` | no network at all (no PR/MR counts, no cloning) |
| `--no-sample` | no zip |
| `--sample-files 5` | sample files per repository (default 8) |
| `--exclude 'src/billing/*'` | never put matching files in the sample (repeatable) |
| `--not-ours 'lib/*'` | leave files or folders that are not your own code out of the hand-written total (repeatable) |
| `--names` | list contributor names and emails (off by default, for privacy) |
| `--out DIR` | output folder |

Run `python3 viden_analyze.py --help` for the rest.

## What it does and does not do

- It only **reads** your repositories. It never commits, pushes or changes a file in them.
- The only network requests are to the GitHub or GitLab API to count pull/merge requests, and `git clone` when you use `--github` / `--gitlab`. `--offline` turns all of that off. It sends no code and no report anywhere.
- The sample zip leaves out: files with anything that looks like a secret, `.env`, key and certificate files, files with config, settings, secret, token, password or key in their name, vendored and generated code, and minified files. It also includes the README. Look through the zip before you send it, and use `--exclude` for anything you would rather keep back.
- Secret findings show the rule, file, line and commit, never the value. Many are test data; the report marks findings in test and docs folders.
- The code is one readable file. Read it, or ask an AI assistant to read it, before you run it.

## Fingerprints (since 1.2.0)

`report.json` identifies each repository's git history by a SHA-256 over all its commit ids (no code, no names), plus the newest and first commit ids. A `fingerprint` over every repository's key numbers, the totals and the sample zip's hash ties the report together. Editing numbers in `report.json` by hand breaks it, so upload the file as the tool wrote it. When the code is delivered to a buyer, the tool is run on it again and must give the same history hashes.

The sample zip replaces the names and email addresses of everyone in the git history with "Developer 1", `developer1@example.invalid` and so on, and any other email address with `person@example.invalid`. Company names in copyright lines are not changed.

## Using it with Claude Code or another AI assistant

Paste this into Claude Code, Cursor, Codex or a similar assistant, in the folder that holds your repositories:

> Clone https://github.com/AlexBThomsen/viden-analyze and read viden_analyze.py first so you can tell me what it does. Then:
> 1. Find my git repositories under this folder. If any are shallow clones, run `git fetch --unshallow` in them.
> 2. If `scc` and `gitleaks` are not installed, offer to install them (Homebrew on Mac, or the release binaries).
> 3. Check whether `gh auth status` and `glab auth status` work, so pull and merge requests can be counted for private repositories. If not, help me sign in.
> 4. Run `python3 viden_analyze.py <folders>`.
> 5. Show me the summary from report.md and the list of possible secrets, and help me check whether any are real.
> 6. List the files in viden-sample.zip so I can decide whether to keep or exclude any of them, and re-run with `--exclude` if I ask.
> Do not upload or send anything. I will email the report and zip myself.

## Licence

MIT (see LICENSE). More about licensing code: https://viden-labs.com/repo-report. Made by Viden Labs ApS, Denmark. Questions: team@viden-labs.com.
