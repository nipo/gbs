"""Tests for the JUnit XML formatter"""

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from gbs.suite.formatters.junit import write_junit_xml
from gbs.suite.model import (
    ProjectReference, ProjectResult, ProjectStatus, Suite, SuiteResult,
    SuiteStatus,
)


def write_error(tmp_path, message, tail):
    """Write a suite with one project in error, return its parsed element"""
    project = ProjectReference(name='p', path=Path('p'))
    result = SuiteResult(
        suite=Suite(name='s', projects=[project]),
        status=SuiteStatus.FAILURE,
        duration=1.0,
        project_results=[ProjectResult(
            project=project,
            status=ProjectStatus.ERROR,
            duration=1.0,
            error_message=message,
            output_tail=tail,
        )],
        total_projects=1,
        errors=1,
    )
    output = tmp_path / 'junit.xml'
    write_junit_xml(result, output)
    return ET.parse(output).getroot().find('testsuite/testcase/error')


@pytest.mark.parametrize('raw, expected', [
    ('\x1b[34m<A & B>\x1b[0m', '<A & B>'),
    ('\x1b[1;31mred\x1b[K', 'red'),
    ('\x1b]0;title\x07text', 'text'),
    ('\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\', 'link'),
    ('\x1b(Btext\x1b7', 'text'),
    ('nul \x00 bell \x07', 'nul \ufffd bell \ufffd'),
    ('cut \x1b[', 'cut \ufffd['),
    ('undecodable \udc80', 'undecodable \ufffd'),
    ('tab\té \U0001f600', 'tab\té \U0001f600'),
])
def test_text_is_valid_xml(tmp_path, raw, expected):
    error = write_error(tmp_path, raw, ['first', raw])

    assert error.get('message') == expected
    assert error.text == 'first\n' + expected
