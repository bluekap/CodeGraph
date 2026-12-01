import tempfile
import unittest
from pathlib import Path

from codegraph.analyzer.artifact_generator import ArtifactGenerator
from codegraph.analyzer.dependency_parser import DependencyParser


SOURCE = '''
from typing import Optional


def resolve(path: str, retries: int = 3) -> Optional[str]:
    """Resolve a path."""


def posonly(a, b: int, /, c, d=1):
    pass


def everything(x, *args: int, flag, mode: str = "r", **kwargs) -> None:
    pass


def bare_star(*, strict: bool = False, name):
    pass


async def fetch(url: str, **kw) -> bytes:
    pass


def big(x=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]):
    pass


@lru_cache(maxsize=None)
def cached(n):
    pass


@dataclass(frozen=True)
class Child(Base, mixins.Mixin, metaclass=Meta):
    """A child."""

    @staticmethod
    def make() -> "Child":
        pass

    @property
    def size(self) -> int:
        pass

    @classmethod
    async def load(cls, *, path: str) -> "Child":
        pass


class Plain:
    def method(self, value):
        pass
'''


def _by_name(items):
    return {item["name"]: item for item in items}


class PythonSignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.symbols = DependencyParser().parse_symbols(Path("mod.py"), SOURCE)
        cls.functions = _by_name(cls.symbols["functions"])
        cls.classes = _by_name(cls.symbols["classes"])

    def test_annotations_defaults_and_return(self):
        fn = self.functions["resolve"]
        self.assertEqual(fn["signature"], "def resolve(path: str, retries: int = 3) -> Optional[str]")
        self.assertEqual(fn["returns"], "Optional[str]")
        self.assertEqual(fn["args"], ["path", "retries"])
        self.assertFalse(fn["is_async"])
        self.assertEqual(fn["decorators"], [])
        self.assertEqual(fn["docstring"], "Resolve a path.")

    def test_positional_only(self):
        self.assertEqual(self.functions["posonly"]["signature"], "def posonly(a, b: int, /, c, d=1)")
        self.assertEqual(self.functions["posonly"]["returns"], "")

    def test_varargs_kwonly_kwargs(self):
        fn = self.functions["everything"]
        self.assertEqual(
            fn["signature"],
            "def everything(x, *args: int, flag, mode: str = 'r', **kwargs) -> None",
        )
        self.assertEqual(fn["args"], ["x", "*args", "flag", "mode", "**kwargs"])
        self.assertEqual(
            self.functions["bare_star"]["signature"],
            "def bare_star(*, strict: bool = False, name)",
        )

    def test_async(self):
        fn = self.functions["fetch"]
        self.assertTrue(fn["is_async"])
        self.assertEqual(fn["signature"], "async def fetch(url: str, **kw) -> bytes")

    def test_long_default_truncated(self):
        sig = self.functions["big"]["signature"]
        self.assertIn("…", sig)
        self.assertLess(len(sig), 110)
        self.assertTrue(sig.startswith("def big(x=[1, 2, 3"))

    def test_function_decorators(self):
        self.assertEqual(self.functions["cached"]["decorators"], ["lru_cache(maxsize=None)"])

    def test_class_bases_decorators_and_methods(self):
        cls = self.classes["Child"]
        self.assertEqual(cls["bases"], ["Base", "mixins.Mixin", "metaclass=Meta"])
        self.assertEqual(cls["decorators"], ["dataclass(frozen=True)"])
        methods = _by_name(cls["methods"])
        self.assertEqual(methods["make"]["decorators"], ["staticmethod"])
        self.assertEqual(methods["make"]["signature"], "def make() -> 'Child'")
        self.assertEqual(methods["size"]["decorators"], ["property"])
        self.assertEqual(methods["size"]["signature"], "def size(self) -> int")
        self.assertEqual(methods["load"]["decorators"], ["classmethod"])
        self.assertTrue(methods["load"]["is_async"])
        self.assertEqual(methods["load"]["signature"], "async def load(cls, *, path: str) -> 'Child'")
        self.assertEqual(self.classes["Plain"]["bases"], [])
        self.assertEqual(_by_name(self.classes["Plain"]["methods"])["method"]["args"], ["self", "value"])


class JsSignatureTests(unittest.TestCase):
    def test_js_signatures_best_effort(self):
        content = (
            "export async function load(path, opts = {}) {}\n"
            "export function generic<T>(items: T[]): T {}\n"
            "const handler = async (req, res) => {}\n"
            "export function weird(a = f(1)) {}\n"
        )
        fns = _by_name(DependencyParser().parse_symbols(Path("a.ts"), content)["functions"])
        self.assertEqual(fns["load"]["signature"], "load(path, opts = {})")
        self.assertEqual(fns["generic"]["signature"], "generic(items: T[])")
        self.assertEqual(fns["handler"]["signature"], "handler(req, res)")
        self.assertEqual(fns["weird"]["signature"], "weird(...)")
        self.assertEqual(fns["load"]["args"], [])


class GenerateModulesSignatureTests(unittest.TestCase):
    def _render(self, symbols):
        data = {"nodes": [{"path": "src/app.py", "symbols": symbols}], "metrics": {}}
        with tempfile.TemporaryDirectory() as temp_dir:
            ArtifactGenerator(temp_dir).generate_modules(data)
            return (Path(temp_dir) / "modules.md").read_text(encoding="utf-8")

    def test_renders_new_signature_fields(self):
        # Render functions and classes separately to stay under MAX_SYMBOLS_PER_FILE.
        symbols = DependencyParser().parse_symbols(Path("mod.py"), SOURCE)
        text = self._render({"classes": [], "functions": symbols["functions"]})
        text += self._render({"classes": symbols["classes"], "functions": []})
        self.assertIn("- fn `resolve(path: str, retries: int = 3) -> Optional[str]`", text)
        self.assertIn("- async fn `fetch(url: str, **kw) -> bytes`", text)
        self.assertIn("- fn `cached(n)` `@lru_cache(maxsize=None)`", text)
        self.assertIn(
            "- class `Child(Base, mixins.Mixin, metaclass=Meta)` `@dataclass(frozen=True)`", text
        )
        self.assertIn("  - `size(self) -> int` `@property`", text)
        self.assertIn("  - async `load(cls, *, path: str) -> 'Child'` `@classmethod`", text)
        self.assertIn("- class `Plain`\n", text)

    def test_old_format_symbol_without_signature(self):
        text = self._render({
            "classes": [{"name": "Old", "docstring": "", "methods": [
                {"name": "run", "docstring": "", "args": ["self", "x"]}
            ]}],
            "functions": [{"name": "main", "docstring": "", "args": ["argv"]}],
        })
        self.assertIn("- class `Old`\n", text)
        self.assertIn("  - `run(self, x)`", text)
        self.assertIn("- fn `main(argv)`", text)


if __name__ == "__main__":
    unittest.main()
