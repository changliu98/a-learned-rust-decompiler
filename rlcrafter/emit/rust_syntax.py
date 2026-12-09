"""Application adapter for the same parser used by emission validators."""
from pathlib import Path

from ..pipeline import budget
from ..limits import get
from .syntax_service import RustSyntax

SERVICE = Path(__file__).with_name('syntax_service.py')


def descriptor():
    from ..oracle.readability import _ensure_tool
    budget.check()
    tool = _ensure_tool(current_sources=True)
    budget.check()
    return dict(helper=str(SERVICE), tool=str(tool))


def query(request):
    service = descriptor()
    syntax = RustSyntax(service['tool'], min(get('optimization.seconds'), budget.remaining()))
    result = syntax(request)
    budget.check()
    return result
