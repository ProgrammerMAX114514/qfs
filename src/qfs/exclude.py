# Copyright 2026 ProgrammerMAX
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Git-style exclusion rules for root-relative POSIX paths."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from pathspec import GitIgnoreSpec


@dataclass(slots=True)
class ExcludeRules:
    patterns: tuple[str, ...]
    _spec: GitIgnoreSpec = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.patterns = tuple(self.patterns)
        self._spec = GitIgnoreSpec.from_lines(list(self.patterns))

    @property
    def has_negation(self) -> bool:
        return any(p.startswith("!") for p in self.patterns)

    @property
    def canonical_json(self) -> str:
        return json.dumps(
            list(self.patterns),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json.encode("utf-8")).hexdigest()

    def is_reserved_root(self, rel_path: str) -> bool:
        return rel_path == ".qfs" or rel_path.startswith(".qfs/")

    def is_excluded(self, rel_path: str, is_dir: bool) -> bool:
        if self.is_reserved_root(rel_path):
            return True
        probe = rel_path + "/" if is_dir and not rel_path.endswith("/") else rel_path
        return bool(self._spec.match_file(probe))
