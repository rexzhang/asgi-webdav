from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from logging import getLogger

from asgi_webdav.config import Config
from asgi_webdav.constants import DEFAULT_HIDE_FILE_IN_DIR_RULES

logger = getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _CompiledHideRule:
    ua_pattern: re.Pattern[str]
    file_pattern: re.Pattern[str]
    raw_rule: str


@lru_cache(maxsize=128)
def _compile_rule(rule: str) -> re.Pattern[str]:
    return re.compile(rule)


class DAVHideFileInDir:
    _ua_to_rule_mapping: dict[str, re.Pattern[str]]
    _ua_to_rule_mapping_lock: asyncio.Lock

    _basic_rule: str | None
    _compiled_rules: tuple[_CompiledHideRule, ...]
    _compiled_basic_rule: re.Pattern[str] | None

    def __init__(self, config: Config):
        self.enable = config.hide_file_in_dir.enable
        self._ua_to_rule_mapping = dict()
        self._ua_to_rule_mapping_lock = asyncio.Lock()
        self._basic_rule = None
        self._compiled_rules = ()
        self._compiled_basic_rule = None
        if not self.enable:
            return

        data_rules: dict[str, str] = dict()

        # merge default rules
        if config.hide_file_in_dir.enable_default_rules:
            data_rules.update(DEFAULT_HIDE_FILE_IN_DIR_RULES)

        # merge user's rules
        for k, v in config.hide_file_in_dir.user_rules.items():
            if k in data_rules:
                data_rules[k] = self._merge_rules(data_rules[k], v)
            else:
                data_rules[k] = v

        if "" in data_rules:
            self._basic_rule = data_rules.pop("")

            # merge basic rule to others
            for k, v in data_rules.items():
                data_rules[k] = self._merge_rules(self._basic_rule, v)

        self._compiled_rules = tuple(
            _CompiledHideRule(
                ua_pattern=re.compile(ua_regex),
                file_pattern=re.compile(rule),
                raw_rule=rule,
            )
            for ua_regex, rule in data_rules.items()
        )
        if self._basic_rule is not None:
            self._compiled_basic_rule = re.compile(self._basic_rule)

    @staticmethod
    def _merge_rules(rules_a: str | None, rules_b: str) -> str:
        if rules_a is None:
            return rules_b

        return f"{rules_a}|{rules_b}"

    def _get_compiled_rule_pair_by_client_user_agent(
        self, ua: str
    ) -> _CompiledHideRule | None:
        for rule in self._compiled_rules:
            if rule.ua_pattern.match(ua) is not None:
                return rule
        return None

    def _get_compiled_rule_by_client_user_agent(
        self, ua: str
    ) -> re.Pattern[str] | None:
        rule = self._get_compiled_rule_pair_by_client_user_agent(ua)
        if rule is not None:
            return rule.file_pattern
        return self._compiled_basic_rule

    def get_rule_by_client_user_agent(self, ua: str) -> str | None:
        rule = self._get_compiled_rule_pair_by_client_user_agent(ua)
        if rule is not None:
            return rule.raw_rule
        return self._basic_rule

    async def resolve_rule(self, ua: str) -> re.Pattern[str] | None:
        if not self.enable:
            return None

        rule = self._ua_to_rule_mapping.get(ua)
        if rule is not None:
            return rule

        async with self._ua_to_rule_mapping_lock:
            rule = self._ua_to_rule_mapping.get(ua)
            if rule is not None:
                return rule
            rule = self._get_compiled_rule_by_client_user_agent(ua)
            if rule is not None:
                self._ua_to_rule_mapping[ua] = rule
            return rule

    @staticmethod
    def is_match_file_name(rule: str | re.Pattern[str], file_name: str) -> bool:
        pattern = _compile_rule(rule) if isinstance(rule, str) else rule
        matched = pattern.match(file_name) is not None
        if logger.isEnabledFor(logging.DEBUG):
            action = "hide it" if matched else "show it"
            logger.debug(f"Rule:{pattern.pattern}, File:{file_name}, {action}")
        return matched

    async def is_match_hide_file_in_dir(self, ua: str, file_name: str) -> bool:
        pattern = await self.resolve_rule(ua)
        if pattern is None:
            return False
        return pattern.match(file_name) is not None
