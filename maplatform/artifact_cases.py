"""Bounded JSON cases for execution-only artifacts; never execute task code here."""
from __future__ import annotations

import json
import math
import re

from .domain import PlatformError, dumps

MAX_CASES = 64
CASE_FORMAT_HINT = (
    'Use a top-level JSON array, e.g. [{"args":[[1,2]],"expected":3}]. '
    'Each case allows only args (array), kwargs (object), and exactly one of expected '
    'or expected_error (exception class name such as "ValueError"). '
    'No wrapper object, name, labels or other fields; put explanations in the review report.'
)


def _json_value(value, depth=0):
    if depth > 24:
        return False
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_json_value(x, depth + 1) for x in value)
    return isinstance(value, dict) and all(isinstance(k, str) and _json_value(v, depth + 1) for k, v in value.items())


def parse_cases(text):
    try:
        def unique_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('Duplicate case field')
                result[key] = value
            return result
        cases = json.loads(text, object_pairs_hook=unique_pairs)
        if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES:
            raise ValueError('Expected a top-level array of 1 to 64 cases, not a wrapper object')
        for case in cases:
            if not isinstance(case, dict) or set(case) - {'args', 'kwargs', 'expected', 'expected_error'}:
                raise ValueError('Case must be an object containing only args, kwargs, expected or expected_error; name is not allowed')
            if ('expected' in case) == ('expected_error' in case):
                raise ValueError('Each case needs exactly one expected result or exception type')
            if not isinstance(case.get('args', []), list) or not isinstance(case.get('kwargs', {}), dict):
                raise ValueError('args must be an array and kwargs an object')
            if any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', k) for k in case.get('kwargs', {})):
                raise ValueError('kwargs must use public Python parameter names')
            if 'expected_error' in case and (not isinstance(case['expected_error'], str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', case['expected_error'])):
                raise ValueError('expected_error must name an exception class')
            if not _json_value(case):
                raise ValueError('Cases must contain bounded, finite JSON values')
        return cases
    except (ValueError, TypeError, RecursionError) as exc:
        raise PlatformError('INVALID_CASES', 'Invalid JSON case artifact: ' + str(exc)[:160] + '. ' + CASE_FORMAT_HINT) from None


def verdicts(cases, observations):
    if not isinstance(observations, list) or len(observations) != len(cases):
        raise PlatformError('SANDBOX_ERROR', 'Black-box runner returned invalid case observations.')
    result = []
    for index, (case, actual) in enumerate(zip(cases, observations)):
        if not isinstance(actual, dict) or set(actual) not in ({'value'}, {'raised'}, {'unserializable'}):
            raise PlatformError('SANDBOX_ERROR', 'Black-box runner returned invalid case observations.')
        if 'expected_error' in case:
            passed = actual.get('raised') == case['expected_error']
            reason = 'exception_mismatch'
        elif 'value' in actual and _json_value(actual['value']):
            # Canonical JSON retains boolean/number distinctions and ignores key order.
            passed = dumps(actual['value']) == dumps(case['expected'])
            reason = 'value_mismatch'
        else:
            passed = False
            reason = 'unexpected_exception_or_unserializable_result'
        result.append({'index': index, 'passed': passed, **({} if passed else {'failure_kind': reason})})
    return result


# Only Docker invokes this script. Expected answers are never sent to task code.
# Reviewer workspaces, sources, test programs, stdout and tracebacks are absent
# from the reply. Source only exists in a fresh container's memory, no volume.
CASE_SCRIPT = r'''
import contextlib, io, json, sys, types
request = json.loads(sys.stdin.buffer.read(1048576))
module = types.ModuleType('artifact_under_test')
observations = []
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        exec(compile(request['source'], '<execution-only-artifact>', 'exec'), module.__dict__)
        function = getattr(module, request['function'])
        if not callable(function) or getattr(function, '__module__', None) != module.__name__:
            raise TypeError('Export must be a function defined by this module')
        for case in request['cases']:
            try:
                value = function(*case.get('args', []), **case.get('kwargs', {}))
            except BaseException as exc:
                observations.append({'raised': type(exc).__name__})
            else:
                try:
                    encoded = json.dumps(value, allow_nan=False)
                    observations.append({'value': json.loads(encoded)})
                except BaseException:
                    observations.append({'unserializable': True})
except BaseException:
    observations = [{'unserializable': True} for _ in request['cases']]
print(json.dumps(observations, ensure_ascii=False, allow_nan=False))
'''
