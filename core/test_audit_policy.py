"""The weekly dependency audit's rules: .github/scripts/audit_policy.py."""
import argparse
import copy
import datetime
import importlib.util
import re
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / '.github' / 'scripts' / 'audit_policy.py'

_spec = importlib.util.spec_from_file_location('audit_policy', SCRIPT)
policy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(policy)

TODAY = datetime.date(2027, 1, 4)
EXCEPTION = {'package': 'pillow', 'version': '13.0.0', 'id': 'CVE-2026-137940',
             'review_by': '2027-01-25', 'why': 'test'}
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
    assert len(problems) == 1 and 'A fix is out' in problems[0] and '13.0.1' in problems[0]


def test_review_date_is_the_last_accepted_day():
    assert judge(today=datetime.date(2027, 1, 25)) == []
    problems = judge(today=datetime.date(2027, 1, 26))
    assert len(problems) == 1 and 'past its review date' in problems[0]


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


@pytest.mark.parametrize('report', [None, {}, [], {'dependencies': None},
                                    {'dependencies': [{'name': 'django', 'version': '5.2.20'}]}])
def test_an_unreadable_report_fails(report):
    assert judge(report) == ['The audit is incomplete: its report could not be read.']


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


def test_command_line_writes_the_reasons_for_the_issue(tmp_path, monkeypatch):
    out = tmp_path / 'out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(out))
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('# c\nDjango==5.2.20\n    # via x\n')
    args = ['--requirements', str(requirements), '--audit-exit', '1', '--report']
    assert policy.main(args + [str(tmp_path / 'missing.json')]) == 1
    assert 'could not be read' in out.read_text()


def skipped_alerts(workflow):
    """Alerts skipped by the pip-audit commands a workflow runs. Comments don't count."""
    text = (ROOT / '.github' / 'workflows' / workflow).read_text()
    lines = [line for line in text.splitlines() if not line.lstrip().startswith('#')]
    commands = [shlex.split(line, comments=True)
                for line in '\n'.join(lines).replace('\\\n', ' ').splitlines()
                if line.strip().startswith('pip-audit ')]
    assert commands, f'no pip-audit command found in {workflow}'
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--ignore-vuln', action='append', default=[])
    return {alert for command in commands for alert in parser.parse_known_args(command)[0].ignore_vuln}


def test_ci_skips_exactly_the_listed_exceptions():
    assert skipped_alerts('ci.yml') == {e['id'] for e in policy.EXCEPTIONS}


def test_weekly_audit_skips_nothing():
    assert skipped_alerts('scheduled-audit.yml') == set()


def test_every_requirement_line_is_read():
    text = (ROOT / 'requirements.txt').read_text()
    assert len(policy.read_pins(text)) == len(re.findall(r'^[A-Za-z0-9]', text, re.M))
