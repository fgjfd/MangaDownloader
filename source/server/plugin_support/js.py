"""Safe pure-Python evaluator for simple site nonce/constant JS expressions."""
import re


def split_js_plus(expression):
    """Split a JS string concatenation on top-level + operators."""
    parts = []
    current = []
    quote = None
    depth = 0
    escaped = False
    for ch in expression:
        if quote is not None:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            current.append(ch)
        elif ch == '(':
            depth += 1
            current.append(ch)
        elif ch == ')':
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == '+' and depth == 0:
            parts.append(''.join(current).strip())
            current = []
        else:
            current.append(ch)
    if current or not parts:
        parts.append(''.join(current).strip())
    return [part for part in parts if part != '']


def _js_unescape_string(literal):
    import ast
    try:
        value = ast.literal_eval(literal)
        return str(value)
    except (SyntaxError, ValueError):
        return literal[1:-1]


def _js_string_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def eval_js_value(expression):
    """Safely evaluate the small constant JS expressions used in Tencent nonce scripts."""
    import math
    text = expression.strip()
    if len(text) >= 2 and text[0] in ('"', "'") and text[-1] == text[0]:
        return _js_unescape_string(text)
    ternary = re.match(r'^(.+?)\?(.+?):(.+)$', text)
    if ternary:
        condition = eval_js_value(ternary.group(1))
        return eval_js_value(ternary.group(2) if condition else ternary.group(3))
    # String literal methods such as '1'.charCodeAt(), "ab".length, "abc".substring(0, 2)
    def str_lit(match):
        return _js_unescape_string(match.group(1) + match.group(2) + match.group(1))
    def char_code(match):
        raw = str_lit(match)
        index = int(match.group(3) or 0)
        return str(ord(raw[index]) if 0 <= index < len(raw) else 0)
    text = re.sub(r'(["\'])(.*?)\1\.charCodeAt\(\s*(\d*)\s*\)', char_code, text)
    text = re.sub(r'(["\'])(.*?)\1\.charAt\(\s*(\d+)\s*\)',
                  lambda m: repr(str_lit(m)[int(m.group(3)):int(m.group(3)) + 1]), text)
    text = re.sub(r'(["\'])(.*?)\1\.substring\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)',
                  lambda m: repr(str_lit(m)[int(m.group(3)):int(m.group(4)) if m.group(4) is not None else None]), text)
    text = re.sub(r'(["\'])(.*?)\1\.substr\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)',
                  lambda m: repr(str_lit(m)[int(m.group(3)):int(m.group(3)) + int(m.group(4))] if m.group(4) is not None else str_lit(m)[int(m.group(3)):]), text)
    text = re.sub(r'(["\'])(.*?)\1\.slice\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)',
                  lambda m: repr(str_lit(m)[int(m.group(3)):int(m.group(4)) if m.group(4) is not None else None]), text)
    text = re.sub(r'(["\'])(.*?)\1\.toUpperCase\(\)', lambda m: repr(str_lit(m).upper()), text)
    text = re.sub(r'(["\'])(.*?)\1\.toLowerCase\(\)', lambda m: repr(str_lit(m).lower()), text)
    text = re.sub(r'(["\'])(.*?)\1\.length', lambda m: str(len(str_lit(m))), text)
    def from_char_code(match):
        codes = [eval_js_value(part) for part in match.group(1).split(',') if part.strip()]
        return repr(''.join(chr(int(code)) for code in codes))
    text = re.sub(r'String\.fromCharCode\(([^()]*)\)', from_char_code, text)
    # The site's own nonce helper JS mocks document.getElementsByTagName('html') as non-empty.
    text = re.sub(r'\bwindow\.\w+', '1', text)
    text = re.sub(r'\bdocument\.(?:children|documentElement|body|head)\b', '1', text)
    text = re.sub(r'document\.getElementsByTagName\(\s*["\']html["\']\s*\)(?:\s*\.\s*length)?',
                  '1', text)
    text = re.sub(r'document\.(?:getElementsByTagName|getElementById|querySelector|querySelectorAll)\([^()]*\)',
                  '0', text)
    text = re.sub(r'\bwindow\b|\bdocument\b', '1', text)
    def negate(match):
        value = int(match.group(2))
        for _ in range(len(match.group(1))):
            value = 0 if value else 1
        return str(value)
    text = re.sub(r'(!+)\s*(\d+)', negate, text)
    text = re.sub(r'~~\s*([0-9.]+)', lambda m: str(int(float(m.group(1)))), text)
    text = re.sub(r'\bparseInt\(', '_int(', text)
    text = re.sub(r'\bparseFloat\(', '_float(', text)
    text = re.sub(r'\bNumber\(', '_float(', text)
    text = re.sub(r'\bMath\.floor\(', '_floor(', text)
    text = re.sub(r'\bMath\.ceil\(', '_ceil(', text)
    text = re.sub(r'\bMath\.round\(', '_round(', text)
    text = re.sub(r'\bMath\.abs\(', '_abs(', text)
    text = re.sub(r'\bMath\.max\(', '_max(', text)
    text = re.sub(r'\bMath\.min\(', '_min(', text)
    text = re.sub(r'Math\.pow\(([^,()]+)\s*,\s*([^,()]+)\)', r'((\1)**(\2))', text)
    text = text.replace('.toString()', '')
    text = re.sub(r'\btrue\b', 'True', text)
    text = re.sub(r'\bfalse\b', 'False', text)
    text = re.sub(r'&&', ' and ', text)
    text = re.sub(r'\|\|', ' or ', text)
    text = text.replace('===', '==').replace('!==', '!=')
    if not re.fullmatch(r'[0-9A-Za-z_\s()+\-*/%&|^<>=!.,\'"]+', text):
        raise ValueError('unsupported nonce expression')
    helpers = {"__builtins__": {}, "_int": int, "_float": float, "_floor": math.floor,
               "_ceil": math.ceil, "_round": lambda value: int(math.floor(float(value) + 0.5)),
               "_abs": abs, "_max": max, "_min": min}
    return eval(text, helpers, {})  # noqa: S307 - whitelisted constants + safe helpers only


def eval_js_number(expression):
    value = eval_js_value(expression)
    return float(value) if isinstance(value, bool) else value


def eval_js_nonce_expr(expression):
    """Evaluate string+number concatenations such as `"a" + (+eval("6")).toString()`."""
    import ast
    parts = []
    for term in split_js_plus(expression.strip()):
        term = term.strip()
        if len(term) >= 2 and term[0] in ('"', "'") and term[-1] == term[0]:
            parts.append(_js_unescape_string(term))
            continue
        match = re.fullmatch(r'\(\+eval\((["\'])(.*?)\1\)\)\.toString\(\)', term)
        if match:
            inner = _js_unescape_string(match.group(1) + match.group(2) + match.group(1))
            parts.append(_js_string_value(eval_js_value(inner)))
            continue
        if term.startswith('eval(') and term.endswith(')'):
            inner_literal = term[5:-1]
            inner = eval_js_value(inner_literal)
            parts.append(_js_string_value(eval_js_value(str(inner))))
            continue
        parts.append(_js_string_value(eval_js_value(term)))
    return ''.join(parts)
