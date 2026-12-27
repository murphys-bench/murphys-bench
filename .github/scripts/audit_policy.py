"""Judge the weekly pip-audit report, including the alerts CI is told to skip.

CI skips an alert with --ignore-vuln so that one with no fix does not block every
pull request. That flag has no end: it keeps skipping after a fix ships. So the
weekly audit skips nothing, and this decides which findings are still acceptable.
A failure here opens a GitHub issue.

An exception is accepted only while it is the exact package, version and alert,
no fix is listed, and its review date has not passed.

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
        # Alert data can lag behind a release, so look again by this date
        # even if no fix has been listed.
        'review_by': '2027-01-25',
        'why': 'A crash in ImageMath, which MB does not use. No fixed release yet.',
    },
]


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


def judge(report, pins, audit_exit, today, exceptions=None):
    """Return the reasons the audit needs a person. An empty list means it passes."""
    exceptions = EXCEPTIONS if exceptions is None else exceptions

    # pip-audit exits 0 (nothing found) or 1 (something found, or it broke).
    if audit_exit not in (0, 1):
        return [f'The audit did not finish (pip-audit exit code {audit_exit}).']
    if not pins:
        return ['The audit is incomplete: no pinned packages were read from requirements.txt.']
    try:
        audited, findings, problems = {}, [], []
        for dep in report['dependencies']:
            name = _name(dep['name'])
            if 'skip_reason' in dep:
                continue
            audited[name] = dep['version']
            for vuln in dep['vulns']:
                findings.append((name, dep['version'], {vuln['id'], *vuln['aliases']},
                                 vuln['id'], list(vuln['fix_versions'])))
    except (KeyError, TypeError, AttributeError):
        return ['The audit is incomplete: its report could not be read.']

    missing = sorted(name for name, version in pins.items() if audited.get(name) != version)
    if missing:
        problems.append('The audit is incomplete: it did not check '
                        + ', '.join(_safe(name) for name in missing) + '.')
    if audit_exit == 1 and not findings:
        problems.append('The audit reported a failure but listed no alert.')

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
            problems.append(f'A fix is out for an alert CI skips: {label}. Fixed in {fixed_in}. '
                            'Update the package and remove the exception.')
        elif today > datetime.date.fromisoformat(exceptions[match]['review_by']):
            problems.append(f'The exception for {label} is past its review date, '
                            f'{exceptions[match]["review_by"]}. Check for a fix, then remove the '
                            'exception or set a new date.')

    if not missing:
        for i, entry in enumerate(exceptions):
            if i not in used:
                problems.append(f'The exception for {entry["package"]} {entry["version"]}, '
                                f'{entry["id"]} no longer matches anything. Remove it.')
    return problems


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
    with open(args.requirements, encoding='utf-8') as handle:
        pins = read_pins(handle.read())

    problems = judge(report, pins, args.audit_exit, datetime.datetime.now(datetime.timezone.utc).date())
    if not problems:
        print(f'Audit passed: {len(pins)} packages checked, {len(EXCEPTIONS)} exception(s) still valid.')
        return 0
    text = '\n'.join(f'- {problem}' for problem in problems)
    print(text)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as handle:
            handle.write(f'reasons<<AUDIT_REASONS_END\n{text}\nAUDIT_REASONS_END\n')
    return 1


if __name__ == '__main__':
    sys.exit(main())
