"""The weekly dependency audit's rules: .github/scripts/audit_policy.py."""
import copy
import datetime
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / '.github' / 'scripts' / 'audit_policy.py'

_spec = importlib.util.spec_from_file_location('audit_policy', SCRIPT)
policy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(policy)

TODAY = datetime.date(2027, 1, 4)
EXCEPTION = {'package': 'pillow', 'version': '13.0.0', 'id': 'CVE-2026-137940',
             'review_on': '2027-01-25', 'why': 'test'}
PINS = {'django': '5.2.20', 'pillow': '13.0.0'}
# Shape taken from a real pip-audit 2.10.1 report, Dec 26 2026.
REPORT = {'dependencies': [
    {'name': 'django', 'version': '5.2.20', 'vulns': []},
    {'name': 'pillow', 'version': '13.0.0', 'vulns': [
        {'id': 'CVE-2026-137940', 'fix_versions': [], 'aliases': ['GHSA-rr9w-vmjp-9cg9'],
         'description': 'x'}]},
], 'fixes': []}


def judge(report=REPORT, pins=PINS, audit_exit=1, today=TODAY, exceptions=(EXCEPTION,)):
    return policy.judge(report, pins, audit_exit, today, list(exceptions))


def changed(edit):
    report = copy.deepcopy(REPORT)
    edit(report['dependencies'])
    return report


def test_known_exception_without_a_fix_passes():
    assert judge() == []


def test_exception_is_matched_by_alias_too():
    def edit(deps):
        deps[1]['vulns'][0].update(id='PYSEC-2026-1', aliases=['CVE-2026-137940'])
    assert judge(changed(edit)) == []


def test_a_listed_fix_fails():
    problems = judge(changed(lambda d: d[1]['vulns'][0].update(fix_versions=['13.0.1'])))
    assert len(problems) == 1 and 'lists a fix' in problems[0] and '13.0.1' in problems[0]


def test_reminder_comes_on_the_review_day_itself():
    assert judge(today=datetime.date(2027, 1, 24)) == []
    problems = judge(today=datetime.date(2027, 1, 25))
    assert len(problems) == 1 and 'due for review (2027-01-25)' in problems[0]


def test_review_days_fall_on_the_day_the_audit_runs():
    assert "cron: '0 13 * * 1'" in workflow_text('scheduled-audit.yml')
    for entry in policy.EXCEPTIONS:
        assert datetime.date.fromisoformat(entry['review_on']).weekday() == 0


def test_another_alert_on_the_same_package_fails():
    def edit(deps):
        deps[1]['vulns'].append({'id': 'CVE-2027-1', 'fix_versions': [], 'aliases': []})
    problems = judge(changed(edit))
    assert len(problems) == 1 and 'New alert: pillow 13.0.0, CVE-2027-1' in problems[0]


def test_an_alert_on_another_package_fails():
    def edit(deps):
        deps[0]['vulns'].append({'id': 'CVE-2027-2', 'fix_versions': ['5.2.21'], 'aliases': []})
    problems = judge(changed(edit))
    assert len(problems) == 1 and 'django' in problems[0] and '5.2.21' in problems[0]


def test_exception_does_not_carry_over_to_another_version():
    report = changed(lambda d: d[1].update(version='13.0.1'))
    problems = judge(report, pins={**PINS, 'pillow': '13.0.1'})
    assert any('New alert' in p for p in problems)
    assert any('no longer matches anything' in p for p in problems)


def test_exception_does_not_cover_the_same_alert_on_another_package():
    def edit(deps):
        deps[0].update(version='13.0.0', vulns=copy.deepcopy(deps[1]['vulns']))
    problems = judge(changed(edit), pins={**PINS, 'django': '13.0.0'})
    assert len(problems) == 1 and 'New alert: django' in problems[0]


def test_stale_exception_fails_when_the_alert_is_gone():
    problems = judge(changed(lambda d: d[1].update(vulns=[])), audit_exit=0)
    assert len(problems) == 1 and 'no longer matches anything' in problems[0]


@pytest.mark.parametrize('edit', [
    lambda d: d.pop(0),
    lambda d: d.__setitem__(0, {'name': 'django', 'skip_reason': 'not found'}),
    lambda d: d[0].update(version='5.2.17'),
], ids=['absent', 'skipped', 'wrong-version'])
def test_a_package_that_was_not_checked_fails(edit):
    problems = judge(changed(edit))
    assert len(problems) == 1 and 'did not check django' in problems[0]


def test_a_skipped_package_fails_even_if_it_is_not_a_pin():
    problems = judge(changed(lambda d: d.append({'name': 'other', 'skip_reason': 'x'})))
    assert len(problems) == 1 and 'did not check other' in problems[0]


@pytest.mark.parametrize('report', [None, {}, [], {'dependencies': None}, {'dependencies': []},
                                    {'dependencies': {}}, {'dependencies': ['django']}])
def test_an_unreadable_report_fails(report):
    problems = judge(report)
    assert len(problems) == 1 and 'could not be read' in problems[0]


@pytest.mark.parametrize('bad', [None, '', {}, 0, 'text', ()], ids=repr)
@pytest.mark.parametrize('field', ['vulns', 'aliases', 'fix_versions', 'clean package vulns'])
def test_a_list_of_the_wrong_type_is_unreadable_not_empty(field, bad):
    def edit(deps):
        if field == 'clean package vulns':
            deps[0]['vulns'] = bad
        elif field == 'vulns':
            deps[1]['vulns'] = bad
        else:
            deps[1]['vulns'][0][field] = bad
    problems = judge(changed(edit))
    assert len(problems) == 1 and 'could not be read' in problems[0]


@pytest.mark.parametrize('bad', [None, '', ' ', 5, []], ids=repr)
@pytest.mark.parametrize('field', ['name', 'version', 'id', 'alias', 'fix', 'alert'])
def test_text_that_is_missing_or_blank_is_unreadable(field, bad):
    def edit(deps):
        vuln = deps[1]['vulns'][0]
        if field in ('name', 'version'):
            deps[1][field] = bad
        elif field == 'id':
            vuln['id'] = bad
        elif field == 'alias':
            vuln['aliases'].append(bad)
        elif field == 'fix':
            vuln['fix_versions'] = [bad]
        else:
            deps[1]['vulns'].append(bad)
    problems = judge(changed(edit))
    assert len(problems) == 1 and 'could not be read' in problems[0]


@pytest.mark.parametrize('field', ['id', 'aliases', 'fix_versions'])
def test_a_missing_alert_field_is_unreadable(field):
    problems = judge(changed(lambda d: d[1]['vulns'][0].pop(field)))
    assert len(problems) == 1 and 'could not be read' in problems[0]


@pytest.mark.parametrize('extra', [
    {'name': 'Django', 'version': '5.2.20', 'vulns': []},
    {'name': 'django', 'skip_reason': 'x'},
    {'name': 'other', 'version': '1', 'vulns': [], 'skip_reason': 'x'},
], ids=['twice', 'checked-and-skipped', 'both-in-one'])
def test_a_package_that_contradicts_itself_is_unreadable(extra):
    problems = judge(changed(lambda d: d.append(extra)))
    assert len(problems) == 1 and 'could not be read' in problems[0]


def test_nothing_found_with_an_alert_listed_fails():
    problems = judge(audit_exit=0)
    assert problems == ['The audit reported nothing found but listed an alert.']


def test_a_crashed_audit_fails():
    assert 'did not finish' in judge(audit_exit=2)[0]


def test_a_failure_with_no_alert_listed_fails():
    problems = judge(changed(lambda d: d[1].update(vulns=[])), exceptions=())
    assert problems == ['The audit reported a failure but listed no alert.']


def test_no_pins_fails():
    assert 'no pinned packages' in judge(pins={})[0]


def test_report_text_cannot_carry_markup_into_the_issue():
    def edit(deps):
        deps[0]['vulns'].append({'id': 'X\n@someone [a](http://b)', 'fix_versions': [], 'aliases': []})
    text = judge(changed(edit))[0]
    assert not re.search(r'[\n@\[\]()]', text)


def test_a_huge_report_still_fits_in_an_issue():
    problems = ['x' * 5000] + [f'New alert {n}. ' + 'y' * 200 for n in range(5000)]
    text = policy.summary(problems)
    assert len(text) < 11000
    assert len(text.splitlines()[0]) == 605 and text.splitlines()[0].endswith('x...')
    shown = text.count('\n')
    assert text.endswith(f'- And {len(problems) - shown} more. The failed run has the full list.')
    assert policy.summary(['a', 'b']) == '- a\n- b'


def workflow_text(name):
    return (ROOT / '.github' / 'workflows' / name).read_text()


def step_block(workflow, step, key):
    """The text of a step's `run: |` or `script: |` block, exactly as GitHub gets it."""
    lines = workflow_text(workflow).split(f'- name: {step}\n')[1].splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f'{key}: |')
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line)
    return textwrap.dedent('\n'.join(block))


def audit_commands(workflow):
    """Every line anywhere in the workflow that calls pip-audit, comments left out."""
    lines = [line for line in workflow_text(workflow).splitlines()
             if not line.lstrip().startswith(('#', '- name:'))]
    return [' '.join(shlex.split(line, comments=True))
            for line in '\n'.join(lines).replace('\\\n', ' ').splitlines() if 'pip-audit' in line]


INSTALL = 'pip install pip-audit==2.10.1'


def test_ci_runs_one_audit_that_skips_exactly_the_listed_exceptions():
    flags = ''.join(f' --ignore-vuln {e["id"]}' for e in policy.EXCEPTIONS)
    assert audit_commands('ci.yml') == [INSTALL, 'pip-audit -r requirements.txt' + flags]


def test_weekly_runs_one_audit_that_skips_nothing():
    assert audit_commands('scheduled-audit.yml') == [
        INSTALL, 'pip-audit -r requirements.txt -f json -o audit-report.json || code=$?']


def run_weekly(tmp_path, report, exit_code):
    """Run the weekly step's own shell with a stand-in pip-audit, then the issue step's own
    JavaScript with a stand-in GitHub. Returns (step exit code, issue)."""
    if not shutil.which('node'):
        if os.environ.get('CI'):
            pytest.fail('node is needed here, or the issue step goes untested')
        pytest.skip('node not installed in this environment')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    saved = tmp_path / 'saved.json'
    saved.write_text(json.dumps(report))
    stand_ins = {
        'pip': 'exit 0',
        'pip-audit': f'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp {shlex.quote(str(saved))} "$2"; shift; done\n'
                     f'exit {exit_code}',
        'python': f'exec {shlex.quote(sys.executable)} "$@"',
    }
    for name, body in stand_ins.items():
        (bin_dir / name).write_text(f'#!/bin/bash\n{body}\n')
        (bin_dir / name).chmod(0o755)
    work = tmp_path / 'work'
    (work / '.github' / 'scripts').mkdir(parents=True)
    shutil.copy(SCRIPT, work / '.github' / 'scripts')
    shutil.copy(ROOT / 'requirements.txt', work)
    output = tmp_path / 'output'
    output.write_text('')
    env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'GITHUB_OUTPUT': str(output)}
    step = subprocess.run(['bash', '-e', '-c', step_block('scheduled-audit.yml', 'CVE gate (pip-audit)', 'run')],
                          cwd=work, env=env, capture_output=True, text=True, timeout=60)

    found = re.fullmatch(r'reasons<<(\S+)\n(.*)\n\1\n', output.read_text(), re.S)
    env['REASONS'] = found.group(2) if found else ''
    env['ISSUE_SCRIPT'] = step_block('scheduled-audit.yml', 'Open an issue on failure', 'script')
    runner = """
        const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
        const github = {rest: {issues: {create: async (issue) => console.log(JSON.stringify(issue))}}};
        const context = {serverUrl: 'https://github.example', repo: {owner: 'o', repo: 'r'}, runId: 7};
        new AsyncFunction('github', 'context', process.env.ISSUE_SCRIPT)(github, context);
    """
    issue = subprocess.run(['node', '-e', runner], env=env, capture_output=True, text=True, timeout=60)
    assert issue.returncode == 0, issue.stderr
    return step.returncode, json.loads(issue.stdout)


def test_the_issue_step_is_connected_to_the_audit_step():
    text = workflow_text('scheduled-audit.yml')
    audit, issue = text.split('- name: CVE gate (pip-audit)\n')[1].split('- name: Open an issue on failure\n')
    assert audit.lstrip().startswith('id: audit\n')
    assert issue.lstrip().startswith('if: failure()\n')
    assert 'REASONS: ${{ steps.audit.outputs.reasons }}\n' in issue


def real_shape_report():
    pins = policy.read_pins((ROOT / 'requirements.txt').read_text())
    return {'dependencies': [{'name': n, 'version': v, 'vulns': []} for n, v in pins.items()], 'fixes': []}


def test_a_listed_fix_travels_all_the_way_into_the_issue(tmp_path):
    entry = policy.EXCEPTIONS[0] if policy.EXCEPTIONS else {'package': 'pillow', 'id': 'CVE-2027-1'}
    report = real_shape_report()
    dep = next(d for d in report['dependencies'] if d['name'] == entry['package'])
    dep['vulns'] = [{'id': entry['id'], 'fix_versions': ['99.0.1'], 'aliases': []}]
    code, issue = run_weekly(tmp_path, report, 1)
    assert code == 1
    assert entry['id'] in issue['body'] and 'Fixed in 99.0.1.' in issue['body']
    assert 'https://github.example/o/r/actions/runs/7' in issue['body']


def test_a_damaged_report_travels_all_the_way_into_the_issue(tmp_path):
    code, issue = run_weekly(tmp_path, {'dependencies': 'x'}, 0)
    assert code == 1 and 'could not be read' in issue['body']


@pytest.mark.parametrize('missing', ['report', 'requirements'])
def test_a_missing_file_fails_with_a_reason(missing, tmp_path, monkeypatch):
    output = tmp_path / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    files = {'report': tmp_path / 'report.json', 'requirements': tmp_path / 'requirements.txt'}
    files['report'].write_text(json.dumps(REPORT))
    files['requirements'].write_text('# c\nDjango==5.2.20\n    # via x\n')
    files[missing].unlink()
    assert policy.main(['--report', str(files['report']), '--requirements', str(files['requirements']),
                        '--audit-exit', '1']) == 1
    assert 'The audit is incomplete' in output.read_text()


def test_every_requirement_line_is_read():
    text = (ROOT / 'requirements.txt').read_text()
    assert len(policy.read_pins(text)) == len(re.findall(r'^[A-Za-z0-9]', text, re.M))
