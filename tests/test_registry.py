import unittest
from unittest.mock import Mock

from campusspot.registry import Registry, UnknownOperation
from campusspot.tool_contract import Tool


class RegistryTests(unittest.TestCase):
    def test_resolve_after_source_mapping_is_cleared_returns_registered_instances(self):
        # Очищаем исходный словарь после регистрации. По каждому имени должен вернуться тот же экземпляр Tool.
        limit = Mock(spec=Tool)
        conflict = Mock(spec=Tool)
        tools = {"limit_check": limit, "conflict_check": conflict}
        registry = Registry(tools)
        tools.clear()

        # Реестр хранит собственное соответствие имён и инструментов.
        self.assertIs(registry.resolve("limit_check"), limit)
        self.assertIs(registry.resolve("conflict_check"), conflict)

    def test_resolve_with_missing_name_raises_unknown_operation(self):
        # Вызывающему коду нужны и код ошибки, и имя инструмента, который не удалось найти.
        registry = Registry({})

        with self.assertRaises(UnknownOperation) as caught:
            registry.resolve("missing")

        self.assertEqual(caught.exception.code, "UNKNOWN_OPERATION")
        self.assertEqual(caught.exception.name, "missing")
