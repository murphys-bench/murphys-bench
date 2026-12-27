"""Judge the weekly pip-audit report, including the alerts CI is told to skip.

CI skips an alert with --ignore-vuln so that one with no fix does not block every
pull request. That flag has no end: it keeps skipping after a fix ships. So the
weekly audit skips nothing, and this decides which findings are still acceptable.
A failure here opens a GitHub issue.

An exception is accepted only while it is the exact package, version and alert,
no fix is listed, and its review day has not come.

To end an exception: update the package, delete its entry here, and delete its
--ignore-vuln flag in .github/workflows/ci.yml. A test fails if the two disagree.
"""
import argparse
import datetime
import json
import os
import re
import sys

EXCEPTIONS = [
    {
        'package': 'pillow',
        'version': '13.0.0',
        'id': 'CVE-2026-137940',
        # Alert data can lag behind a release. From this day on the audit asks
        # for a fresh look, even if it lists no fix. It runs on Mondays; this is one.
        'review_on': '2027-01-25',
        'why': 'A crash in ImageMath, which MB does not use. No fixed release yet.',
    },
]


# GitHub refuses an issue over 65,536 characters.
MAX_LINE = 600
MAX_TEXT = 10000


def _name(value):
    return re.sub(r'[-_.]+', '-', str(value)).lower()


def _safe(value):
    """Report text ends up in a GitHub issue, so keep plain characters only."""
    return re.sub(r'[^A-Za-z0-9._+-]', '?', str(value))[:80]


def read_pins(text):
    """{name: version} for every pinned line of requirements.txt."""
    pins = {}
    for line in text.splitlines():
        match = re.match(r'([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)', line)
        if match:
            pins[_name(match.group(1))] = match.group(2)
    return pins


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('expected text')
    return value


def _list(value):
    if not isinstance(value, list):
        raise ValueError('expected a list')
    return value


def read_report(report):
    """Return (audited, skipped, findings), or raise ValueError if any part is not as expected.

    Strict on purpose. A field of the wrong type can look empty, and an empty
    list of alerts or fixes is what a clean result looks like.
    """
    if not isinstance(report, dict) or not _list(report.get('dependencies')):
        raise ValueError('no packages listed')
    audited, skipped, findings = {}, set(), []
    for dep in report['dependencies']:
        if not isinstance(dep, dict):
            raise ValueError('expected a package')
        name = _name(_text(dep.get('name')))
        if name in audited or name in skipped:
            raise ValueError('package listed twice')
        if 'skip_reason' in dep:
            if 'vulns' in dep:
                raise ValueError('package both skipped and checked')
            skipped.add(name)
            continue
        audited[name] = _text(dep.get('version'))
        for vuln in _list(dep.get('vulns')):
            if not isinstance(vuln, dict):
                raise ValueError('expected an alert')
            main_id = _text(vuln.get('id'))
            ids = {main_id, *(_text(alias) for alias in _list(vuln.get('aliases')))}
            fixes = [_text(fix) for fix in _list(vuln.get('fix_versions'))]
            findings.append((name, audited[name], ids, main_id, fixes))
    return audited, skipped, findings


def judge(report, pins, audit_exit, today, exceptions=None):
    """Return the reasons the audit needs a person. An empty list means it passes."""
    exceptions = EXCEPTIONS if exceptions is None else exceptions

    # pip-audit exits 0 (nothing found) or 1 (something found, or it broke).
    if audit_exit not in (0, 1):
        return [f'The audit did not finish (pip-audit exit code {audit_exit}).']
    if not pins:
        return ['The audit is incomplete: no pinned packages were read from requirements.txt.']
    try:
        audited, skipped, findings = read_report(report)
    except ValueError as error:
        return [f'The audit is incomplete: its report could not be read ({error}).']

    problems = []
    unchecked = sorted(skipped | {name for name, version in pins.items()
                                  if audited.get(name) != version})
    if unchecked:
        problems.append('The audit is incomplete: it did not check '
                        + ', '.join(_safe(name) for name in unchecked) + '.')
    if audit_exit == 1 and not findings:
        problems.append('The audit reported a failure but listed no alert.')
    if audit_exit == 0 and findings:
        problems.append('The audit reported nothing found but listed an alert.')

    used = set()
    for name, version, ids, main_id, fixes in findings:
        match = next((i for i, e in enumerate(exceptions)
                      if e['package'] == name and e['version'] == version and e['id'] in ids), None)
        label = f'{_safe(name)} {_safe(version)}, {_safe(main_id)}'
        fixed_in = ', '.join(_safe(fix) for fix in fixes)
        if match is None:
            problems.append(f'New alert: {label}. '
                            + (f'Fixed in {fixed_in}.' if fixes else 'No fix is listed yet.'))
            continue
        used.add(match)
        if fixes:
            problems.append(f'The audit lists a fix for an alert CI skips: {label}. '
                            f'Fixed in {fixed_in}. Update the package and remove the exception.')
        elif today >= datetime.date.fromisoformat(exceptions[match]['review_on']):
            problems.append(f'The exception for {label} is due for review '
                            f'({exceptions[match]["review_on"]}). Check for a fix, then remove '
                            'the exception or set a new date.')

    if not unchecked:
        for i, entry in enumerate(exceptions):
            if i not in used:
                problems.append(f'The exception for {entry["package"]} {entry["version"]}, '
                                f'{entry["id"]} no longer matches anything. Remove it.')
    return problems


def summary(problems):
    """The reasons as a list, short enough for GitHub to accept as an issue."""
    lines, size = [], 0
    for problem in problems:
        line = f'- {problem}' if len(problem) <= MAX_LINE else f'- {problem[:MAX_LINE]}...'
        if size + len(line) > MAX_TEXT:
            lines.append(f'- And {len(problems) - len(lines)} more. The failed run has the full list.')
            break
        lines.append(line)
        size += len(line) + 1
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', required=True)
    parser.add_argument('--requirements', required=True)
    parser.add_argument('--audit-exit', required=True, type=int)
    args = parser.parse_args(argv)

    try:
        with open(args.report, encoding='utf-8') as handle:
            report = json.load(handle)
    except (OSError, ValueError):
        report = None
    try:
        with open(args.requirements, encoding='utf-8') as handle:
            pins = read_pins(handle.read())
    except (OSError, ValueError):
        pins = {}

    problems = judge(report, pins, args.audit_exit, datetime.datetime.now(datetime.timezone.utc).date())
    if not problems:
        print(f'Audit passed: {len(pins)} packages checked, {len(EXCEPTIONS)} exception(s) still valid.')
        return 0
    print('\n'.join(f'- {problem}' for problem in problems))
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as handle:
            handle.write(f'reasons<<AUDIT_REASONS_END\n{summary(problems)}\nAUDIT_REASONS_END\n')
    return 1


if __name__ == '__main__':
    sys.exit(main())
