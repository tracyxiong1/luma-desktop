"""Small decimal expressions in the Launcher. No scripting or name lookup."""
from decimal import Context, Decimal, DecimalException, Inexact, Subnormal, localcontext
import re


TOKEN = re.compile(r'[0-9]+(?:\.[0-9]*)?|\.[0-9]+|[-+*/()]')
SIGNS = str.maketrans({'−': '-', '×': '*', '÷': '/'})
MAX_LENGTH = 128
MAX_TOKENS = 63
MAX_DEPTH = 8
PRECISION = 24


def calculate(text):
    if not text or len(text) > MAX_LENGTH:
        return {}
    text = text.translate(SIGNS)
    tokens = TOKEN.findall(text)
    # Unmatched characters, names, implicit multiplication and exponents
    # must never silently turn into a different expression.
    if (len(tokens) > MAX_TOKENS or ''.join(tokens) != ''.join(text.split())
            or not any(token in ('+', '-', '*', '/') for token in tokens)
            or any(len(token.replace('.', '')) > PRECISION for token in tokens)):
        return {}

    position = 0
    operations = 0

    def take(*options):
        nonlocal position
        if position < len(tokens) and tokens[position] in options:
            position += 1
            return tokens[position - 1]

    def operand(depth):
        nonlocal position
        negative = take('-', '+') == '-'
        if take('('):
            if depth >= MAX_DEPTH:
                raise ValueError
            value = expression(depth + 1)
            if not take(')'):
                raise ValueError
        else:
            if position == len(tokens) or tokens[position][0] not in '0123456789.':
                raise ValueError
            value = Decimal(tokens[position])
            position += 1
        return -value if negative else value

    def product(depth):
        nonlocal operations
        value = operand(depth)
        while operator := take('*', '/'):
            operations += 1
            right = operand(depth)
            value = value * right if operator == '*' else value / right
        return value

    def expression(depth):
        nonlocal operations
        value = product(depth)
        while operator := take('+', '-'):
            operations += 1
            right = product(depth)
            value = value + right if operator == '+' else value - right
        return value

    with localcontext(Context(prec=PRECISION, Emin=-PRECISION, Emax=PRECISION - 1)) as context:
        context.traps[Subnormal] = True
        try:
            result = expression(0)
        except (DecimalException, ValueError):
            return {}
        if position != len(tokens) or not operations or not result.is_finite():
            return {}
        label = format(result, 'f') if result else '0'
        if '.' in label:
            label = label.rstrip('0').rstrip('.')
        return dict(value=label, approximate=context.flags[Inexact])
