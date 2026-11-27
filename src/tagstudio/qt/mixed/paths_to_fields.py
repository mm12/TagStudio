# ** TODO list
# UI bugs
# x When preview loads, it extends below the apply button, likely because scrollbar isn't calculated
# x progress item: show a truncated path or find a way to show the full path without breaking the UI
# - we likely need additonal checks for `nonModal` to ensure we cannot interact with other windows
#   in a way that breaks something
# x when adding fields, they shrink other fields instead of taking from preview box or adding scroll
#   - only when not resized after inital open?
# - move 'apply even if populated' down?
#
# Functionality
# - exiting while job is running keeps job running?
# - clean up helpers that throttle UI updates, since they don't seem to work very well.
# x does the cancel button actually work? NO, we need a cancel while running
# x add a mode that only tries to check empty entries, instead of whole library (future, custom?)
# - optimize library search further
# x make mappings persistent across sessions (import/export for now)
# - add some way to skip populating all of a field if something is absent
# x warn on non-existing regex key
# x special field to add exact tag matches?
# x Tags functionality: need a mode to only get new items so it doesnt take forever and stuff, like 
#   only_empty_entries mode, which doesn't work even if theres no fields at all on tag edits for
#   some reason
# Code Cleanup Ideas
# - make it generic/reusable
#   List of core functions that can be used elsewhere:
#     - Preview/Apply iterator + view
#     - Entry path search helpers 
#         - regex input
#         - empty items only
#         - untagged items
#         - skip if populated
#         - use filename only
#     - Single mapping row (field selector + value editor)
#        - we will want more options for this in the future, ie adding a checkbox to the row
#   What the new path_to_fields.py should contain:
#      - Calls to show the search helper
#      - Call to render mapping rows, passing in the 'fields' list
#      - Calls to get the preview/apply iterators
#      - Helper for the iterator to call to add the values to the entries
# ** 

from __future__ import annotations

import json
import os
import re
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtGui import QGuiApplication, QTextOption
from PySide6.QtWidgets import (
  QCheckBox,
  QComboBox,
  QFormLayout,
  QFrame,
  QHBoxLayout,
  QLabel,
  QLineEdit,
  QMessageBox,
  QPlainTextEdit,
  QProgressBar,
  QPushButton,
  QScrollArea,
  QSizePolicy,
  QVBoxLayout,
  QWidget,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from tagstudio.core.library.alchemy.enums import FieldTypeEnum
from tagstudio.core.library.alchemy.fields import FieldID
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.models import Entry
from tagstudio.core.utils.types import unwrap
try:
  from tagstudio.i18n.translations import Translations
except ImportError:
  from tagstudio.qt.translations import Translations
from tagstudio.qt.utils.custom_runnable import CustomRunnable
from tagstudio.qt.utils.function_iterator import FunctionIterator

if TYPE_CHECKING:
  try:
    from tagstudio.qt.qt_driver import QtDriver
  except ImportError:
    from tagstudio.qt.ts_qt import QtDriver


@dataclass
class PathFieldRule:
  """Define how to extract data from a path and map to fields.

  pattern: Full regex applied to the entry path (string form). Supports
    numbered groups ($1) and named groups ($name / ${name}).
  fields:  A list of (field_key, template) pairs. Templates can contain
    placeholders like "$1", "$name", or "${name}". Dicts are accepted
    for backward compatibility and will be converted preserving iteration order.
  use_filename_only: If True, match only against the filename, else full path.
  flags: Regex flags OR'd, e.g. re.IGNORECASE.
  """

  pattern: str
  fields: list[tuple[str, str]]
  use_filename_only: bool = False
  flags: int = 0

  def __post_init__(self) -> None:
    # Back-compat: allow callers/tests to pass a dict mapping.
    if isinstance(self.fields, dict):
      self.fields = list(self.fields.items())

  def compile(self) -> re.Pattern[str]:
    return re.compile(self.pattern, self.flags)


@dataclass
class EntryFieldUpdate:
  entry_id: int
  path: str
  # list of (field_key, value) to preserve duplicates and order
  updates: list[tuple[str, str]] = field(default_factory=list)
  # Any warnings related to this update (e.g. missing regex groups)
  warnings: list[str] = field(default_factory=list)
  # Existing entry values for mapped keys, captured during preview scan.
  existing_values_by_key: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class PreviewProgress:
  index: int
  total: int | None
  path: str
  update: EntryFieldUpdate | None


PLACEHOLDER_RE = re.compile(
  r"\$(?:\{(?P<n1>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<n2>[A-Za-z_][A-Za-z0-9_]*)|(?P<i>\d+))(?P<op>\+\+|--)?"
)

# Separator used to encode a per-mapping delimiter into the template value
TAG_DELIM_SEP = "\x1f"


def _expand_template(template: str, match: re.Match[str]) -> str:
  def repl(m: re.Match[str]) -> str:
    original = ""
    if (idx := m.group("i")) is not None:
      try:
        original = match.group(int(idx)) or ""
      except IndexError:
        original = ""
    else:
      name = m.group("n1") or m.group("n2")
      if name:
        original = match.groupdict().get(name, "") or ""

    op = m.group("op")
    if not op:
      return original

    # Apply simple numeric transforms with zero-fill preservation
    if original.isdigit():
      width = len(original)
      try:
        num = int(original)
        if op == "++":
          num += 1
        elif op == "--":
          num -= 1
        return str(num).zfill(width)
      except ValueError:
        return original
    return original

  return PLACEHOLDER_RE.sub(repl, template)


def _extract_template_group_refs(template: str) -> list[tuple[str, int | str]]:
  """Extract placeholder references as (kind, value) tuples.

  kind is "index" for numbered groups and "name" for named groups.
  """
  refs: list[tuple[str, int | str]] = []
  for ph in PLACEHOLDER_RE.finditer(template):
    if ph.group("i") is not None:
      with suppress(Exception):
        refs.append(("index", int(ph.group("i"))))
      continue
    name = ph.group("n1") or ph.group("n2")
    if name:
      refs.append(("name", name))
  return refs


def _iter_entries(library: Library) -> Iterable[Entry]:
  # Iterate in small batches to avoid long startup time from one giant joined query.
  with Session(library.engine) as session:
    entry_ids = list(session.scalars(select(Entry.id).order_by(Entry.id)))

  batch_size = 500
  for batch_start in range(0, len(entry_ids), batch_size):
    batch_ids = entry_ids[batch_start : batch_start + batch_size]
    yield from library.get_entries_full(batch_ids)


def iter_preview_paths_to_fields(
  library: Library,
  rules: list[PathFieldRule],
  only_unset: bool = True,
  *,
  cancel_callback: Callable[[], bool] | None = None,
  only_entries_without_fields: bool = False,
  only_entries_without_tags: bool = False,
  ignored_tag_categories: set[str] | None = None,
) -> Iterator[PreviewProgress]:
  compiled: list[
    tuple[PathFieldRule, re.Pattern[str], list[tuple[str, str, list[tuple[str, int | str]]]]]
  ] = []
  for r in rules:
    compiled.append(
      (
        r,
        r.compile(),
        [(key, tmpl, _extract_template_group_refs(tmpl)) for key, tmpl in r.fields],
      )
    )

  ignore_set = {
    s.strip().lower()
    for s in (ignored_tag_categories or set())
    if s and s.strip()
  }
  tags_filter_handled_in_sql = only_entries_without_tags and not ignored_tag_categories

  def _tag_in_ignored_categories(tag, _ignore_set: set[str] = ignore_set) -> bool:
    try:
      name = getattr(tag, "name", None)
      is_cat = bool(getattr(tag, "is_category", False))
      parents = list(getattr(tag, "parent_tags", []) or [])
      # Direct category tag with matching name
      if is_cat and isinstance(name, str) and name.strip().lower() in _ignore_set:
        return True
      # Belongs to a parent category with matching name
      for p in parents:
        try:
          p_name = getattr(p, "name", None)
          p_is_cat = bool(getattr(p, "is_category", False))
          if p_is_cat and isinstance(p_name, str) and p_name.strip().lower() in _ignore_set:
            return True
        except Exception:
          continue
    except Exception:
      pass
    return False

  try:
    total = library.entry_count()
  except Exception:
    total = None


  base_path = None
  try:
    folder_obj = getattr(library, "folder", None)
    if folder_obj is not None:
      base_path = getattr(folder_obj, "path", None)
  except Exception:
    base_path = None

  for index, entry in enumerate(
    _iter_entries(library),
    start=1,
  ):
    if cancel_callback and cancel_callback():
      break

    # Build once per entry to avoid repeated `Entry.fields` property work.
    text_fields = getattr(entry, "text_fields", []) or []
    datetime_fields = getattr(entry, "datetime_fields", []) or []
    entry_fields = [*text_fields, *datetime_fields]

    # Optionally skip entries that already have any fields on them
    if only_entries_without_fields:
      try:
        if entry_fields:
          # Entry has at least one field
          continue
      except Exception:
        pass
    # Optionally treat entries with only tags in ignored categories as "untagged"
    if only_entries_without_tags and not tags_filter_handled_in_sql:
      try:
        tags_set = getattr(entry, "tags", None)
        if tags_set:
          # Remove ignored-category tags to determine if entry is effectively tagged
          effective_tags = [t for t in tags_set if not _tag_in_ignored_categories(t)]
          if effective_tags:
            # Has at least one non-ignored tag: skip
            continue
          # else: no tags or only ignored-category tags -> treat as untagged (do not skip)
      except Exception:
        # On any error, fall back to the original behavior
        try:
          if getattr(entry, "tags", None):
            continue
        except Exception:
          pass

    try:
      if base_path is not None:
        rel = entry.path.relative_to(base_path)
        full_path = rel.as_posix()
      else:
        full_path = (
          entry.path.as_posix()
          if hasattr(entry.path, "as_posix")
          else str(entry.path).replace("\\", "/")
        )
    except Exception:
      full_path = (
        entry.path.as_posix()
        if hasattr(entry.path, "as_posix")
        else str(entry.path).replace("\\", "/")
      )

    pending_list: list[tuple[str, str]] = []
    missing_placeholders: set[str] = set()

    skip_keys: set[str] = set()
    if only_unset:
      for f in entry_fields:
        if (f.value or "") != "":
          with suppress(Exception):
            skip_keys.add(str(getattr(f, "type_key", "")))

    for rule, cre, field_specs in compiled:
      target = entry.filename if rule.use_filename_only else full_path
      m = cre.search(target)
      if not m:
        continue

      for key, tmpl, group_refs in field_specs:
        if only_unset and key in skip_keys:
          continue
        value = _expand_template(tmpl, m).strip()
        if value == "":
          continue

        # Detect placeholders that reference non-existent regex groups
        for kind, ref in group_refs:
          if kind == "index":
            idx = int(ref)
            if idx < 1 or idx > m.re.groups:
              missing_placeholders.add(f"${idx}")
          else:
            name = str(ref)
            if name not in m.re.groupindex:
              missing_placeholders.add(f"${name}")

        pending_list.append((key, value))

    update = None
    if pending_list:
      warnings: list[str] = []
      existing_values_by_key: dict[str, list[str]] = {}
      touched_keys = {k for k, _ in pending_list}
      for f in entry_fields:
        with suppress(Exception):
          fkey = str(getattr(f, "type_key", ""))
          if fkey in touched_keys:
            existing_values_by_key.setdefault(fkey, []).append(f.value or "")
      if missing_placeholders:
        # Create human-friendly warnings
        for ph_name in sorted(missing_placeholders):
          warnings.append(
            Translations.format("paths_to_fields.msg.bad_regex_groups", groups=ph_name)
          )
      update = EntryFieldUpdate(
        entry_id=entry.id,
        path=full_path,
        updates=pending_list,
        warnings=warnings,
        existing_values_by_key=existing_values_by_key,
      )

    yield PreviewProgress(index=index, total=total, path=full_path, update=update)


def preview_paths_to_fields(
  library: Library,
  rules: list[PathFieldRule],
  only_unset: bool = True,
  *,
  only_entries_without_fields: bool = False,
  only_entries_without_tags: bool = False,
  ignored_tag_categories: set[str] | None = None,
) -> list[EntryFieldUpdate]:
  """Return a dry-run of field updates inferred from entry paths.

  - Respects existing non-empty field values when only_unset=True.
  - Supports multiple rules; first matching rule contributes its mapped fields.
  """
  results: list[EntryFieldUpdate] = []
  for progress in iter_preview_paths_to_fields(
    library,
    rules,
    only_unset=only_unset,
    only_entries_without_fields=only_entries_without_fields,
    only_entries_without_tags=only_entries_without_tags,
    ignored_tag_categories=ignored_tag_categories,
  ):
    if progress.update:
      results.append(progress.update)
  return results


def _with_db_lock_retry(
  fn: Callable[..., Any],
  *args: Any,
  max_retries: int = 50,
  initial_delay: float = 0.05,
  max_delay: float = 0.5,
  cancel_check: Callable[[], bool] | None = None,
  **kwargs: Any,
) -> Any:
  """Execute a database operation with exponential backoff if the database is locked."""
  delay = initial_delay
  for attempt in range(max_retries):
    if cancel_check and cancel_check():
      return None
    try:
      return fn(*args, **kwargs)
    except Exception as exc:
      msg = str(exc).lower()
      if ("locked" in msg or "busy" in msg) and attempt < max_retries - 1:
        time.sleep(delay)
        delay = min(delay * 1.5, max_delay)
        continue
      raise


# ** TODO: document the optional 'field_types' parameter (maps field keys to FieldTypeEnum)
def apply_paths_to_fields(
  library: Library,
  updates: list[EntryFieldUpdate],
  *,
  create_missing_field_types: bool = True,
  overwrite: bool = False,
  field_types: dict[str, FieldTypeEnum] | None = None,
  allow_existing: bool = False,
  entries_cache: dict[int, Entry] | None = None,
  cancel_check: Callable[[], bool] | None = None,
) -> int:
  """Apply field updates to entries.

  - If a field key doesn't exist, optionally create a new ValueType.
  - If the field already exists on an entry:
    - Overwrite when overwrite=True
    - Otherwise only fill when existing value is empty or None unless allow_existing=True,
      in which case new values are appended without replacing existing ones.

  Returns the count of individual field updates applied.
  """
  applied = 0

  for upd in updates:
    if cancel_check and cancel_check():
      break

    entry = None
    if entries_cache is not None:
      entry = entries_cache.get(upd.entry_id)
    if entry is None:
      entry = unwrap(
        _with_db_lock_retry(library.get_entry_full, upd.entry_id, cancel_check=cancel_check)
      )

    # Group proposed updates by field key to handle duplicates and overwrites deterministically
    grouped: dict[str, list[str]] = {}
    for key, value in upd.updates:
      grouped.setdefault(key, []).append(value)

    for key, values in grouped.items():
      if cancel_check and cancel_check():
        break

      # Special-case: apply exact tag matches when mapping uses the TAGS key.
      # Values are expected to be one or more tag names possibly separated by
      # whitespace (e.g. "cat dog"). We resolve each name via
      # `library.get_tag_by_name` and call `library.add_tags_to_entries`.
      # Only treat the special UI selector value "TAGS" as tag-add instructions.
      # Avoid matching generic field keys like "tags" which may refer to textual
      # fields and could otherwise be interpreted as instructions to modify
      # tags (leading to unexpected removals/changes).
      if key == "TAGS":
        # Collect unique tag ids to add for this entry
        tag_ids: set[int] = set()
        for v in values:
          if not v:
            continue
          # Decode optional per-mapping delimiter encoded into the value
          delim = None
          actual = v
          if TAG_DELIM_SEP in v:
            try:
              delim, actual = v.split(TAG_DELIM_SEP, 1)
            except Exception:
              delim = None
              actual = v
          # empty delim => whitespace splitting
          if delim is None or delim == "":
            parts = [p for p in re.split(r"\s+", actual.strip()) if p]
          else:
            parts = [p for p in re.split(re.escape(delim), actual.strip()) if p]
          # If there are no tokens after splitting, skip this value
          if not parts:
            continue
          for name in parts:
            try:
              t = _with_db_lock_retry(
                library.get_tag_by_name,
                name,
                cased=False,
                check_alternate=True,
                cancel_check=cancel_check,
              )
            except Exception:
              t = None
            if t is not None:
              # Tag object should have `id` attribute
              with suppress(Exception):
                tag_ids.add(int(t.id))
        if tag_ids:
          try:
            added = _with_db_lock_retry(
              library.add_tags_to_entries,
              upd.entry_id,
              list(tag_ids),
              cancel_check=cancel_check,
            )
            applied += int(added or 0)
          except Exception as e:
            if "locked" in str(e).lower():
              raise
            pass
        # move on to next key
        continue
      # ensure field type exists if requested
      if create_missing_field_types:
        _ensure_fn = getattr(library, "ensure_value_type", None)
        ftype = FieldTypeEnum.TEXT_LINE
        if field_types and key in field_types:
          ftype = field_types[key]
        if callable(_ensure_fn):
          _with_db_lock_retry(
            _ensure_fn, key, name=None, field_type=ftype, cancel_check=cancel_check
          )
        else:
          try:
            _with_db_lock_retry(library.get_value_type, key, cancel_check=cancel_check)
          except Exception:
            _create_fn = (
              getattr(library, "create_value_type", None)
              or getattr(library, "add_value_type", None)
            )
            if callable(_create_fn):
              _with_db_lock_retry(
                _create_fn, key, name=None, field_type=ftype, cancel_check=cancel_check
              )
            else:
              _with_db_lock_retry(library.get_value_type, key, cancel_check=cancel_check)
      else:
        _with_db_lock_retry(library.get_value_type, key, cancel_check=cancel_check)

      existing_fields = [f for f in entry.fields if f.type_key == key]
      existing_values = [(f.value or "") for f in existing_fields]
      # De-duplicate incoming values while preserving order
      seen: set[str] = set()
      dedup_values: list[str] = []
      for v in values:
        if v not in seen:
          dedup_values.append(v)
          seen.add(v)
      values = dedup_values

      if overwrite:
        # Overwrite existing in order, then append any remaining values
        for i, val in enumerate(values):
          if i < len(existing_fields):
            # Only write if changing the value
            if (existing_values[i] if i < len(existing_values) else "") != val:
              _with_db_lock_retry(
                library.update_entry_field,
                entry.id,
                existing_fields[i],
                val,
                cancel_check=cancel_check,
              )
              applied += 1
          else:
            # Skip appending if exact duplicate already exists
            if val in existing_values:
              continue
            if _with_db_lock_retry(
              library.add_field_to_entry,
              entry.id,
              field_id=key,
              value=val,
              cancel_check=cancel_check,
            ):
              applied += 1
        continue

      if not allow_existing and any(val != "" for val in existing_values):
        continue

      # Fill empty slots first without disturbing existing populated values
      remaining: list[str] = []
      seen_existing = set(existing_values)
      for val in values:
        if val in seen_existing:
          continue
        if val not in remaining:
          remaining.append(val)

      for f in existing_fields:
        if not remaining:
          break
        current = f.value or ""
        if current != "":
          continue
        next_val = remaining.pop(0)
        if current != next_val:
          _with_db_lock_retry(
            library.update_entry_field,
            entry.id,
            f,
            next_val,
            cancel_check=cancel_check,
          )
          applied += 1
          existing_values.append(next_val)
          seen_existing.add(next_val)

      for val in remaining:
        if val in seen_existing:
          continue
        if _with_db_lock_retry(
          library.add_field_to_entry,
          entry.id,
          field_id=key,
          value=val,
          cancel_check=cancel_check,
        ):
          applied += 1
          seen_existing.add(val)
          existing_values.append(val)

  return applied


# ================= UI: Paths → Fields Modal ================


class _MappingRow(QWidget):
  def __init__(self, parent: QWidget | None = None) -> None:
    super().__init__(parent)
    layout = QHBoxLayout(self)
    layout.setContentsMargins(0, 0, 0, 0)
    # Field selector: choose from built-in FieldID
    self.field_select = QComboBox()
    for fid in FieldID:
      self.field_select.addItem(fid.value.name, fid.name)
    # Proof-of-concept: allow exact tag matching by choosing TAGS
    # (not part of FieldID) so templates can resolve tag names to actual
    # tag objects and add them to entries via library APIs.
    self.field_select.addItem("TAGS", "TAGS")
    # Single-line editor
    self.val_edit_line = QLineEdit()
    self.val_edit_line.setPlaceholderText(Translations["paths_to_fields.template_placeholder"])
    # Multi-line editor (for TEXT_BOX fields)
    self.val_edit_box = QPlainTextEdit()
    self.val_edit_box.setPlaceholderText(Translations["paths_to_fields.template_placeholder"])
    self.val_edit_box.setFixedHeight(64)
    # Delimiter input for tag mappings (small, hidden unless TAGS selected)
    self.delim_edit = QLineEdit()
    self.delim_edit.setPlaceholderText("delimiter (space)")
    self.delim_edit.setFixedWidth(48)
    self.remove_btn = QPushButton("-")
    self.remove_btn.setFixedWidth(28)
    layout.addWidget(self.field_select)
    layout.addWidget(self.val_edit_line)
    layout.addWidget(self.val_edit_box)
    layout.addWidget(self.delim_edit)
    layout.addWidget(self.remove_btn)

    # Start with proper editor based on current selection
    self._update_editor_kind()
    self.field_select.currentIndexChanged.connect(self._update_editor_kind)


  def as_pair(self) -> tuple[str, str] | None:
    editor = self._current_value_editor()
    v = (
      editor.toPlainText().strip()
      if isinstance(editor, QPlainTextEdit)
      else editor.text().strip()
    )
    if not v:
      return None
    fid_name = self.field_select.currentData()
    # For TAGS mapping encode the delimiter into the returned value so the
    # apply step can split correctly per-row. Use a rarely-used separator
    # character to avoid colliding with normal text.
    if fid_name == "TAGS":
      delim = self.delim_edit.text()
      # empty => use single space as default
      if delim is None or delim == "":
        delim = " "
      return (str(fid_name), f"{delim}{TAG_DELIM_SEP}{v}")
    return (str(fid_name), v)

  def to_dict(self) -> dict | None:
    """Serialize the mapping row to a simple dict or return None if empty."""
    editor = self._current_value_editor()
    v = (
      editor.toPlainText().strip()
      if isinstance(editor, QPlainTextEdit)
      else editor.text().strip()
    )
    if not v:
      return None
    fid_name = self.field_select.currentData()
    data: dict = {"field": str(fid_name), "value": v}
    if fid_name == "TAGS":
      delim = self.delim_edit.text() or " "
      data["delimiter"] = delim
    return data

  def from_dict(self, data: dict) -> None:
    """Restore the mapping row from a dict produced by `to_dict`.

    Missing keys are ignored; if `field` does not match any combo entry the
    selection is left unchanged.
    """
    try:
      field_key = data.get("field")
      if field_key is not None:
        for i in range(self.field_select.count()):
          if self.field_select.itemData(i) == field_key:
            self.field_select.setCurrentIndex(i)
            break
      # ensure the correct editor is visible for the selected field
      self._update_editor_kind()
      val = data.get("value")
      if val is not None:
        editor = self._current_value_editor()
        if isinstance(editor, QPlainTextEdit):
          editor.setPlainText(val)
        else:
          editor.setText(val)
      if field_key == "TAGS":
        delim = data.get("delimiter")
        if delim is not None:
          self.delim_edit.setText(delim)
    except Exception:
      # Best-effort restore; ignore problems
      pass

  def _current_value_editor(self) -> QLineEdit | QPlainTextEdit:
    # TEXT_BOX => multi-line, else single-line
    try:
      fid_name = self.field_select.currentData()
      ftype = (
        FieldID[fid_name].value.type
        if fid_name in FieldID.__members__
        else FieldTypeEnum.TEXT_LINE
      )
    except Exception:
      ftype = FieldTypeEnum.TEXT_LINE
    return self.val_edit_box if ftype == FieldTypeEnum.TEXT_BOX else self.val_edit_line

  def _update_editor_kind(self) -> None:
    editor = self._current_value_editor()
    use_box = isinstance(editor, QPlainTextEdit)
    self.val_edit_box.setVisible(use_box)
    self.val_edit_line.setVisible(not use_box)
    # Show delimiter input only when the special TAGS option is selected
    try:
      fid_name = self.field_select.currentData()
      self.delim_edit.setVisible(fid_name == "TAGS")
    except Exception:
      self.delim_edit.setVisible(False)



class PathsToFieldsModal(QWidget):
  def __init__(self, library: Library, driver: QtDriver) -> None:
    super().__init__()
    self.library = library
    self.driver = driver
    self.setWindowTitle(Translations["paths_to_fields.title"])  # fallback shows [key]
    self.setWindowModality(Qt.WindowModality.NonModal) # Fine to use other windows while processing
    self.setMinimumSize(720, 640)
    self.resize(720, 1200)

    self._preview_results: list[EntryFieldUpdate] = []
    self._preview_running = False
    self._apply_running = False
    self._cancel_preview = False
    self._cancel_apply = False
    self._preview_iterator: FunctionIterator | None = None
    self._preview_runnable: CustomRunnable | None = None
    self._apply_iterator: FunctionIterator | None = None
    self._apply_runnable: CustomRunnable | None = None
    self._progress_prefix = ""
    self._progress_cancel_handler: Callable[[], None] | None = None
    self._last_progress_update = 0.0
    self._progress_update_interval = 0.12
    self._pending_progress: PreviewProgress | None = None
    self._progress_flush_timer = QTimer(self)
    self._progress_flush_timer.setSingleShot(True)
    self._progress_flush_timer.timeout.connect(self._handle_progress_flush_timeout)
    self._preview_update_buffer: list[str] = []
    self._preview_buffer_timer = QTimer(self)
    self._preview_buffer_timer.setSingleShot(True)
    self._preview_buffer_timer.timeout.connect(self._flush_preview_buffer)
    self._preview_buffer_interval_ms = 160
    self._worker_error: str | None = None
    # Cache entries fetched during preview/apply to reduce repeated DB calls
    self._entry_cache: dict[int, Entry] = {}
    self._apply_match_count = 0

    root = QVBoxLayout(self)
    root.setContentsMargins(8, 8, 8, 8)

    title = QLabel(Translations["paths_to_fields.title"])  # may show [paths_to_fields.title]
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    title.setStyleSheet("font-weight:600;font-size:14px;padding:6px 0")
    desc = QLabel(
      Translations[
        "paths_to_fields.description"
      ]
    )
    desc.setWordWrap(True)
    desc.setAlignment(Qt.AlignmentFlag.AlignCenter)

    # Pattern and options (use a FormLayout to tie label to input)
    form = QWidget()
    form_layout = QFormLayout(form)
    form_layout.setContentsMargins(0, 0, 0, 0)
    form_layout.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    form_layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
    form_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

    pattern_label = QLabel(Translations["paths_to_fields.pattern_label"])
    self.pattern_edit = QPlainTextEdit()
    self.pattern_edit.setPlaceholderText(r"^(?P<folder>[^/]+)/(?P<stem>[^_]+)_(?P<page>\d+)\.[^.]+$")
    self.pattern_edit.setFixedHeight(80)
    self.pattern_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    pattern_label.setBuddy(self.pattern_edit)

    self.filename_only_cb = QCheckBox(Translations["paths_to_fields.use_filename_only"])
    self.allow_existing_cb = QCheckBox(Translations["paths_to_fields.allow_existing"])
    # Only check entries that have no fields at all
    self.only_empty_entries_cb = QCheckBox(
      Translations["paths_to_fields.exclude_field_populated"]
    )
    # Only apply to entries that have no tags (untagged/new entries)
    self.only_untagged_cb = QCheckBox(Translations["paths_to_fields.exclude_tag_populated"])
    # Optional: ignore tags belonging to these category names when determining "untagged"
    self.ignore_tag_categories_edit = QLineEdit()
    self.ignore_tag_categories_edit.setPlaceholderText("ignore categories (comma-separated)")

    form_layout.addRow(pattern_label, self.pattern_edit)
    form_layout.addRow(self.filename_only_cb)
    form_layout.addRow(self.allow_existing_cb)
    form_layout.addRow(self.only_empty_entries_cb)
    form_layout.addRow(self.only_untagged_cb)
    form_layout.addRow(self.ignore_tag_categories_edit)

    # Ensure the form block doesn't vertically stretch on resize
    form.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    # Mappings section
    map_label = QLabel(Translations["paths_to_fields.mappings_label"])
    # Use a scrollable container for mappings so adding rows doesn't
    # force other widgets (like the preview) to shrink.
    map_container = QWidget()
    self.map_v = QVBoxLayout(map_container)
    self.map_v.setContentsMargins(0, 0, 0, 0)
    self.map_v.setSpacing(6)
    map_scroll = QScrollArea()
    map_scroll.setWidgetResizable(True)
    map_scroll.setWidget(map_container)
    # Limit the mappings area height so it yields space to the preview; if
    # mappings exceed this height a scrollbar will appear instead.
    # Allow mappings to expand vertically to show as many rows as possible
    # before the preview area grows. Keep a reasonable cap so the preview can
    # still expand once mappings reach this limit.
    map_scroll.setMaximumHeight(800)
    map_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    self.add_map_btn = QPushButton(Translations["paths_to_fields.add_mapping"])
    self.add_map_btn.clicked.connect(self._add_mapping_row)

    # Clipboard import/export buttons for testing macro settings
    self.export_map_btn = QPushButton(
      Translations["paths_to_fields.export_mappings"]
    )
    self.import_map_btn = QPushButton(
      Translations["paths_to_fields.import_mappings"]
    )
    self.export_map_btn.clicked.connect(self._export_macro_to_clipboard)
    self.import_map_btn.clicked.connect(self._import_macro_from_clipboard)

    # Preview area
    self.preview_btn = QPushButton(Translations["paths_to_fields.preview"])
    self.preview_btn.clicked.connect(self._on_preview)
    self.preview_area = QPlainTextEdit()
    self.preview_area.setReadOnly(True)
    self.preview_area.setFrameShape(QFrame.Shape.StyledPanel)
    self.preview_area.setPlaceholderText(Translations["paths_to_fields.preview_empty"])
    self.preview_area.setMinimumHeight(200)
    # Prevent the preview area from growing indefinitely when content is appended.
    # Use a preferred vertical size policy so the widget shows a scrollbar instead
    # of expanding and pushing the Apply button off-screen.
    self.preview_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    # Ensure vertical scrollbar appears as needed.
    self.preview_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    # Prevent the preview area from becoming taller than a reasonable cap
    # so it won't push or overlap the Apply button when large content is added.
    # Use a modest default that fits within the dialog's min size.
    self.preview_area.setMaximumHeight(360)
    self.preview_area.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

    self.progress_container = QWidget()
    self.progress_container.setVisible(False)
    self.progress_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    progress_layout = QVBoxLayout(self.progress_container)
    progress_layout.setContentsMargins(0, 0, 0, 0)
    progress_layout.setSpacing(4)

    self.progress_label = QLabel()
    self.progress_label.setWordWrap(False)
    self.progress_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    self.progress_label.setVisible(False)

    progress_bar_row = QHBoxLayout()
    progress_bar_row.setContentsMargins(0, 0, 0, 0)
    progress_bar_row.setSpacing(6)

    self.progress_bar = QProgressBar()
    self.progress_bar.setMinimumWidth(240)
    self.progress_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    self.progress_bar.setTextVisible(True)

    self.progress_cancel_btn = QPushButton(Translations["generic.cancel"])
    self.progress_cancel_btn.setVisible(False)
    self.progress_cancel_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    self.progress_cancel_btn.clicked.connect(self._handle_progress_cancel)

    progress_bar_row.addWidget(self.progress_bar)
    progress_bar_row.addWidget(self.progress_cancel_btn)

    progress_layout.addWidget(self.progress_label)
    progress_layout.addLayout(progress_bar_row)

    # Apply
    self.apply_btn = QPushButton(Translations["generic.apply_alt"])  # existing key
    self.apply_btn.setMinimumWidth(100)
    self.apply_btn.clicked.connect(self._on_apply)

    # Ensure pressing Enter in editors doesn't trigger any default button
    # Explicitly disable default behaviors on buttons
    for b in (self.preview_btn, self.apply_btn):
      try:
        b.setAutoDefault(False)
        b.setDefault(False)
      except Exception:
        pass

    # Layout assembly
    root.addWidget(title)
    root.addWidget(desc)
    root.addWidget(form)
    root.addWidget(map_label)
    root.addWidget(map_scroll)
    # Map controls row (Add / Export / Import)
    map_btn_row = QHBoxLayout()
    map_btn_row.setContentsMargins(0, 0, 0, 0)
    map_btn_row.addWidget(self.add_map_btn)
    map_btn_row.addWidget(self.export_map_btn)
    map_btn_row.addWidget(self.import_map_btn)
    root.addLayout(map_btn_row)
    root.addWidget(self.preview_btn, alignment=Qt.AlignmentFlag.AlignLeft)
    root.addWidget(self.progress_container)
    root.addWidget(self.preview_area)
    root.addWidget(self.apply_btn, alignment=Qt.AlignmentFlag.AlignCenter)

    # Prefer to allocate extra vertical space to mappings first, then the
    # preview. Higher stretch means more space when expanding the window.
    root.setStretchFactor(map_scroll, 3)
    root.setStretchFactor(self.preview_area, 1)

    # Seed one mapping row
    self._add_mapping_row()

    # Ensure preview max height is sensible relative to the dialog size.
    # This prevents the preview from overlapping the Apply button on small windows.
    self._update_preview_max_height()

  def resizeEvent(self, event) -> None:  # type: ignore[override]  # noqa: N802
    super().resizeEvent(event)
    self._update_preview_max_height()

  def showEvent(self, event) -> None:  # type: ignore[override]  # noqa: N802
    super().showEvent(event)
    # Recompute when shown to account for initial layout sizes
    self._update_preview_max_height()

  def _update_preview_max_height(self) -> None:
    try:
      total_h = max(300, self.height())
      # Reserve some vertical space for other controls (title/desc/form/mappings/buttons)
      # and allow the preview to occupy up to ~45% of the dialog height.
      cap = max(160, int(total_h * 0.45))
      self.preview_area.setMaximumHeight(cap)
    except Exception:
      # Be conservative on any error and leave the existing cap alone
      pass

  def _add_mapping_row(self):
    row = _MappingRow()
    row.remove_btn.clicked.connect(lambda: self._remove_row(row))
    self.map_v.addWidget(row)
    return row

  def _remove_row(self, row: _MappingRow):
    row.setParent(None)

  def _export_macro_to_clipboard(self) -> None:
    """Serialize current settings and copy JSON to the clipboard."""
    try:
      data = self.get_macro_settings()
      text = json.dumps(data, ensure_ascii=False)
      QGuiApplication.clipboard().setText(text)
      QMessageBox.information(
        self,
        Translations["paths_to_fields.title"],
        Translations["paths_to_fields.porter.msg.copied"],
      )
    except Exception as e:
      QMessageBox.critical(
        self,
        Translations["paths_to_fields.title"],
        Translations.format("paths_to_fields.porter.msg.export_fail", err=str(e)),
      )
  def _import_macro_from_clipboard(self) -> None:
    """Read JSON from the clipboard and attempt to restore settings."""
    try:
      text = QGuiApplication.clipboard().text()
      if not text or not text.strip():
        QMessageBox.warning(self, 
                            Translations["paths_to_fields.title"], 
                            Translations["paths_to_fields.porter.msg.import_fail.empty"])
        return
      payload = json.loads(text)
      if not isinstance(payload, dict):
        QMessageBox.warning(
          self,
          Translations["paths_to_fields.title"],
          Translations["paths_to_fields.porter.msg.import_fail.nojson"],
        )
        return
      self.set_macro_settings(payload)
      QMessageBox.information(
        self,
        Translations["paths_to_fields.title"],
        Translations["paths_to_fields.porter.msg.imported"],
      )
    except json.JSONDecodeError as e:
      QMessageBox.critical(
        self,
        Translations["paths_to_fields.title"],
        Translations.format(
          "paths_to_fields.porter.msg.import_fail.badjson",
          err=str(e))
      )
    except Exception as e:
      QMessageBox.critical(
        self,
        Translations["paths_to_fields.title"],
        Translations.format(
          "paths_to_fields.porter.msg.import_fail.generic",
          err=str(e)),
      )

  def get_macro_settings(self) -> dict:
    """Return a serializable dict representing the modal's current settings."""
    settings: dict = {}
    settings["pattern"] = self.pattern_edit.toPlainText().strip()
    settings["use_filename_only"] = self.filename_only_cb.isChecked()
    settings["allow_existing"] = self.allow_existing_cb.isChecked()
    settings["only_empty_entries"] = self.only_empty_entries_cb.isChecked()
    settings["only_untagged"] = self.only_untagged_cb.isChecked()
    # Store ignored tag categories as a comma-separated string
    settings["ignored_tag_categories"] = self.ignore_tag_categories_edit.text().strip()
    mappings: list[dict] = []
    for i in range(self.map_v.count()):
      w = self.map_v.itemAt(i).widget()
      if isinstance(w, _MappingRow):
        d = w.to_dict()
        if d:
          mappings.append(d)
    settings["mappings"] = mappings
    return settings

  def set_macro_settings(self, data: dict) -> None:
    """Restore modal state from a dict produced by `get_macro_settings`.

    This performs a best-effort restore and ignores invalid entries.
    """
    try:
      pat = data.get("pattern")
      if pat is not None:
        self.pattern_edit.setPlainText(str(pat))
      self.filename_only_cb.setChecked(bool(data.get("use_filename_only", False)))
      self.allow_existing_cb.setChecked(bool(data.get("allow_existing", False)))
      self.only_empty_entries_cb.setChecked(bool(data.get("only_empty_entries", False)))
      self.only_untagged_cb.setChecked(bool(data.get("only_untagged", False)))
      # Restore ignored tag categories input
      try:
        self.ignore_tag_categories_edit.setText(str(data.get("ignored_tag_categories", "")))
      except Exception:
        self.ignore_tag_categories_edit.setText("")

      # Clear existing mapping rows
      for i in reversed(range(self.map_v.count())):
        widget = self.map_v.itemAt(i).widget()
        if widget is not None:
          widget.setParent(None)

      mappings = data.get("mappings", []) or []
      for m in mappings:
        row = self._add_mapping_row()
        with suppress(Exception):
          row.from_dict(m)

      # Ensure at least one mapping row exists
      if self.map_v.count() == 0:
        self._add_mapping_row()
    except Exception:
      # Best-effort restore; ignore any error
      pass

  def _collect_rules(self) -> tuple[list[PathFieldRule], dict[str, FieldTypeEnum]] | None:
    pattern = self.pattern_edit.toPlainText().strip()
    if not pattern:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Warning)
      msg_box.setWindowTitle(Translations["window.title.error"])  # reuse common title
      msg_box.setText(Translations["paths_to_fields.msg.enter_pattern"])
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      return None
    fields_list: list[tuple[str, str]] = []
    f_types: dict[str, FieldTypeEnum] = {}
    for i in range(self.map_v.count()):
      w = self.map_v.itemAt(i).widget()
      if isinstance(w, _MappingRow):
        kv = w.as_pair()
        if kv:
          fields_list.append(kv)
          # No custom fields support in UI; backend keeps optional field_types for tests
    if not fields_list:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Warning)
      msg_box.setWindowTitle(Translations["window.title.error"])  # reuse common title
      msg_box.setText(Translations["paths_to_fields.msg.add_mapping"])
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      return None
    try:
      cre = re.compile(pattern)
    except re.error as e:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Critical)
      msg_box.setWindowTitle(Translations["paths_to_fields.msg.invalid_regex_title"])
      msg_box.setText(Translations["paths_to_fields.msg.invalid_regex_title"])
      msg_box.setInformativeText(str(e))
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      return None

    # Validate that templates don't reference non-existent regex groups.
    missing_placeholders: set[str] = set()
    for _, tmpl in fields_list:
      for ph in PLACEHOLDER_RE.finditer(tmpl):
        if ph.group("i") is not None:
          try:
            idx = int(ph.group("i"))
            # valid numeric groups are 1..cre.groups
            if idx < 1 or idx > cre.groups:
              missing_placeholders.add(f"${idx}")
          except Exception:
            missing_placeholders.add(f"${ph.group('i')}")
        else:
          name = ph.group("n1") or ph.group("n2")
          if name and name not in cre.groupindex:
            missing_placeholders.add(f"${name}")

    if missing_placeholders:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Warning)
      msg_box.setWindowTitle(Translations["paths_to_fields.title"])
      missing_list = ", ".join(sorted(missing_placeholders))
      msg_box.setText( # **TODO paths_to_fields.msg.missing_placeholder
        Translations.format("paths_to_fields.msg.bad_regex_groups", groups=missing_list)
      )
      msg_box.setInformativeText(
        Translations["paths_to_fields.msg.warning_prompt_action"]
      )
      cancel_btn = msg_box.addButton(
        Translations["generic.cancel"],
        QMessageBox.ButtonRole.RejectRole,
      )
      msg_box.addButton(
        Translations["generic.close"],
        QMessageBox.ButtonRole.AcceptRole,
      )
      msg_box.exec_()
      if msg_box.clickedButton() is cancel_btn:
        return None
    rule = PathFieldRule(
      pattern=pattern,
      fields=fields_list,
      use_filename_only=self.filename_only_cb.isChecked(),
    )
    return [rule], f_types

  def _on_preview(self):
    if self._preview_running or self._apply_running:
      return
    r = self._collect_rules()
    if not r:
      return
    rules, _ = r
    self.preview_area.clear()
    self._preview_results = []

    try:
      total = self.library.entry_count()
    except Exception:
      total = None

    self._cancel_preview = False
    self._preview_running = True
    self._set_controls_enabled(enabled=False)

    if self._preview_buffer_timer.isActive():
      self._preview_buffer_timer.stop()
    self._preview_update_buffer.clear()
    self._start_progress(
      label=Translations["paths_to_fields.preview"],
      total=total,
      cancel_handler=self._request_preview_cancel,
    )

    # Parse ignored categories from input
    raw_ignored = self.ignore_tag_categories_edit.text() or ""
    ignored_set = {s.strip() for s in raw_ignored.split(",") if s and s.strip()}

    def generator():
      return iter_preview_paths_to_fields(
        self.library,
        rules,
        only_unset=False,
        cancel_callback=lambda: self._cancel_preview,
        only_entries_without_fields=self.only_empty_entries_cb.isChecked(),
        only_entries_without_tags=self.only_untagged_cb.isChecked(),
        ignored_tag_categories=ignored_set if ignored_set else None,
      )

    iterator = FunctionIterator(generator)
    iterator.value.connect(self._handle_preview_progress)

    runnable = CustomRunnable(iterator.run)
    runnable.done.connect(self._finalize_preview)
    runnable.error.connect(self._handle_worker_error)

    self._preview_iterator = iterator
    self._preview_runnable = runnable
    QThreadPool.globalInstance().start(runnable)

  def _on_apply(self):
    if self._preview_running or self._apply_running:
      return
    r = self._collect_rules()
    if not r:
      return
    rules, f_types = r
    allow_existing = self.allow_existing_cb.isChecked()
    # Parse ignored categories from input
    raw_ignored = self.ignore_tag_categories_edit.text() or ""
    ignored_set = {s.strip() for s in raw_ignored.split(",") if s and s.strip()}

    try:
      total = self.library.entry_count()
    except Exception:
      total = None

    self._apply_running = True
    self._apply_match_count = 0
    self._set_controls_enabled(enabled=False)
    self._cancel_apply = False
    self._start_progress(
      label=Translations["paths_to_fields.progress.label.initial"],
      total=total,
      cancel_handler=self._request_apply_cancel,
    )

    def generator():
      return self._iter_apply_with_prepare(
        rules,
        f_types,
        allow_existing,
        ignored_set if ignored_set else None,
      )

    iterator = FunctionIterator(generator)
    iterator.value.connect(self._handle_apply_progress)

    runnable = CustomRunnable(iterator.run)
    runnable.done.connect(self._finalize_apply)
    runnable.error.connect(self._handle_worker_error)

    self._apply_iterator = iterator
    self._apply_runnable = runnable
    QThreadPool.globalInstance().start(runnable)

  def _iter_apply_with_prepare(
    self,
    rules: list[PathFieldRule],
    field_types: dict[str, FieldTypeEnum],
    allow_existing: bool,
    ignored_tag_categories: set[str] | None,
  ) -> Iterator[PreviewProgress]:
    previews: list[EntryFieldUpdate] = []

    for progress in iter_preview_paths_to_fields(
      self.library,
      rules,
      only_unset=not allow_existing,
      cancel_callback=lambda: self._cancel_apply,
      only_entries_without_fields=self.only_empty_entries_cb.isChecked(),
      only_entries_without_tags=self.only_untagged_cb.isChecked(),
      ignored_tag_categories=ignored_tag_categories,
    ):
      if self._cancel_apply:
        break
      if progress.update:
        previews.append(progress.update)
      # Keep the UI responsive and show preparation progress immediately.
      yield PreviewProgress(
        index=progress.index,
        total=progress.total,
        path=progress.path,
        update=None,
      )

    if self._cancel_apply:
      return

    self._apply_match_count = len(previews)
    if not previews:
      return

    # Reset progress denominator from library-scan count to apply count.
    yield PreviewProgress(index=0, total=len(previews), path="", update=None)
    yield from self._iter_apply_updates(previews, field_types, allow_existing)

  def _iter_apply_updates(
    self,
    previews: list[EntryFieldUpdate],
    field_types: dict[str, FieldTypeEnum],
    allow_existing: bool,
  ) -> Iterator[PreviewProgress]:
    try:
      from tagstudio.core.library.alchemy import library as _libmod  # local import
    except Exception:
      _libmod = None

    class _NoInfoLogger:
      def __init__(self, base):
        self._base = base

      def info(self, *_, **__):  # suppress info noise during bulk apply
        return None

      def debug(self, *_, **__):
        return None

      def warning(self, *args, **kwargs):
        return self._base.warning(*args, **kwargs)

      def error(self, *args, **kwargs):
        return self._base.error(*args, **kwargs)

      def exception(self, *args, **kwargs):
        return self._base.exception(*args, **kwargs)

      def __getattr__(self, name):
        return getattr(self._base, name)

    _saved_logger = None
    if _libmod is not None and hasattr(_libmod, "logger"):
      _saved_logger = _libmod.logger
      _libmod.logger = _NoInfoLogger(_saved_logger)

    # Batch-oriented apply: pre-resolve tags and ensure value types once,
    # then process previews in chunks. This reduces repeated lookups.
    total = len(previews)
    batch_size = 200

    # Collect distinct tag names and field keys across all previews
    tag_names: set[str] = set()
    value_keys: set[str] = set()
    for p in previews:
      for k, v in p.updates:
        if k == "TAGS":
          # decode optional delim encoded into value
          if TAG_DELIM_SEP in v:
            try:
              delim, actual = v.split(TAG_DELIM_SEP, 1)
            except Exception:
              actual = v
          else:
            actual = v
          parts = [p for p in re.split(r"\s+", actual.strip()) if p]
          for name in parts:
            tag_names.add(name)
        else:
          value_keys.add(k)

    # Resolve tag names to ids once
    tag_name_to_id: dict[str, int] = {}
    for name in sorted(tag_names):
      try:
        t = self.library.get_tag_by_name(name, cased=False, check_alternate=True)
      except Exception:
        t = None
      if t is not None:
        with suppress(Exception):
          tag_name_to_id[name] = int(t.id)

    # Ensure value types once (best-effort)
    if value_keys:
      ensure_fn = getattr(self.library, "ensure_value_type", None)
      create_fn = (
        getattr(self.library, "create_value_type", None)
        or getattr(self.library, "add_value_type", None)
      )
      for key in sorted(value_keys):
        ftype = FieldTypeEnum.TEXT_LINE
        if field_types and key in field_types:
          ftype = field_types[key]
        try:
          if callable(ensure_fn):
            ensure_fn(key, name=None, field_type=ftype)
          elif callable(create_fn):
            create_fn(key, name=None, field_type=ftype)
          else:
            # fallback to calling get_value_type to raise if missing
            self.library.get_value_type(key)
        except Exception:
          # best-effort: continue
          pass

    try:
      for batch_start in range(0, total, batch_size):
        if getattr(self, "_cancel_apply", False):
          break
        batch = previews[batch_start : batch_start + batch_size]

        # Group by folder to detect folder-level common tag additions
        folder_map: dict[str, list[EntryFieldUpdate]] = {}
        for upd in batch:
          folder = os.path.dirname(upd.path) if upd.path else ""
          folder_map.setdefault(folder, []).append(upd)

        # Apply folder-level tag additions in bulk when possible
        for _folder, ups in folder_map.items():
          if len(ups) < 2:
            continue
          # collect tag ids to add for this folder (union of identical tags across entries)
          folder_tag_ids: set[int] = set()
          for u in ups:
            for k, v in u.updates:
              if k != "TAGS":
                continue
              if TAG_DELIM_SEP in v:
                try:
                  delim, actual = v.split(TAG_DELIM_SEP, 1)
                except Exception:
                  actual = v
              else:
                actual = v
              parts = [p for p in re.split(r"\s+", actual.strip()) if p]
              for name in parts:
                tid = tag_name_to_id.get(name)
                if tid is not None:
                  folder_tag_ids.add(tid)
          if folder_tag_ids:
            try:
              entry_ids = [u.entry_id for u in ups]
              _with_db_lock_retry(
                self.library.add_tags_to_entries,
                entry_ids,
                list(folder_tag_ids),
                cancel_check=lambda: getattr(self, "_cancel_apply", False),
              )
            except Exception:
              # best-effort bulk add; ignore failures and fallback to per-entry adds
              pass

        # Apply per-entry updates; reuse `apply_paths_to_fields` per entry
        # Prefetch entries for this batch and populate the entry cache
        try:
          entry_ids = [u.entry_id for u in batch]
          entries = _with_db_lock_retry(
            self.library.get_entries_full,
            entry_ids,
            cancel_check=lambda: getattr(self, "_cancel_apply", False),
          )
          for e in entries:
            try:
              self._entry_cache[int(e.id)] = e
            except Exception:
              continue
        except Exception:
          # best-effort prefetch; continue if it fails
          pass

        for i, upd in enumerate(batch, start=batch_start + 1):
          if getattr(self, "_cancel_apply", False):
            break
          try:
            apply_paths_to_fields(
              self.library,
              [upd],
              create_missing_field_types=False,
              field_types=field_types,
              allow_existing=allow_existing,
              entries_cache=self._entry_cache,
              cancel_check=lambda: getattr(self, "_cancel_apply", False),
            )
          except Exception:
            pass
          yield PreviewProgress(index=i, total=total, path=upd.path, update=upd)
    finally:
      if _saved_logger is not None and _libmod is not None:
        _libmod.logger = _saved_logger

  def _append_preview_update(self, upd: EntryFieldUpdate) -> None:
    lines: list[str] = []
    # Show any warnings (e.g. missing regex groups) before the entry path
    if getattr(upd, "warnings", None):
      for w in upd.warnings:
        lines.append(f"⚠ {w}")
    lines.append(upd.path)
    existing_by_key = getattr(upd, "existing_values_by_key", {}) or {}
    for key, value in upd.updates:
      existing_vals = list(existing_by_key.get(key, []))
      allow_existing = self.allow_existing_cb.isChecked()
      # Flag duplicates before generic already_set so we only warn for actual conflicts
      if value in existing_vals and value != "":
        marker = Translations["paths_to_fields.preview.markers.duplicate"]
        conflict_vals = [v for v in existing_vals if v == value]
      else:
        already_set = any(val != "" for val in existing_vals)
        marker = (
          Translations["paths_to_fields.preview.markers.already_set"]
          if already_set and not allow_existing
          else None
        )
        conflict_vals = [v for v in existing_vals if v != ""] if marker else []
      prefix = f"⚠ {marker} — " if marker else ""
      conflict_note = ""
      if marker and conflict_vals:
        dedup_conflicts = list(dict.fromkeys(conflict_vals))
        conflicts_str = ", ".join(dedup_conflicts)
        if conflicts_str:
          conflict_note = f" (current: {conflicts_str})"
      lines.append(f"  - {prefix}{key}: {value}{conflict_note}")
    text = "\n".join(lines)
    self._preview_update_buffer.append(text)
    if not self._preview_buffer_timer.isActive():
      self._preview_buffer_timer.start(self._preview_buffer_interval_ms)

  def _handle_preview_progress(self, progress: PreviewProgress) -> None:
    self._update_progress(progress)
    if progress.update:
      self._preview_results.append(progress.update)
      self._append_preview_update(progress.update)

  def _handle_apply_progress(self, progress: PreviewProgress) -> None:
    self._update_progress(progress)

  def _flush_pending_progress(self) -> None:
    if self._pending_progress is not None:
      if self._progress_flush_timer.isActive():
        self._progress_flush_timer.stop()
      self._update_progress(self._pending_progress, force=True)
      self._pending_progress = None

  def _flush_preview_buffer(self) -> None:
    if not self._preview_update_buffer:
      return
    combined = "\n".join(self._preview_update_buffer)
    self._preview_update_buffer.clear()
    self.preview_area.appendPlainText(combined)
    self.preview_area.ensureCursorVisible()

  def _update_progress(self, progress: PreviewProgress, *, force: bool = False) -> None:
    self._pending_progress = progress
    now = time.perf_counter()
    if not force and (now - self._last_progress_update) < self._progress_update_interval:
      if not self._progress_flush_timer.isActive():
        self._progress_flush_timer.start(int(self._progress_update_interval * 1000))
      return
    self._last_progress_update = now
    self._progress_flush_timer.start(round(self._progress_update_interval * 1000))
    if self._progress_flush_timer.isActive():
      self._progress_flush_timer.stop()

    total = progress.total or 0
    current = progress.index
    percent: int | None = None
    if total > 0:
      current = min(progress.index, total)
      self.progress_bar.setRange(0, total)
      self.progress_bar.setValue(current)
      try:
        percent = round((current / total) * 100)
      except ZeroDivisionError:
        percent = 0
      percent = max(0, min(100, percent))
      prefix = self._progress_prefix.strip()
      bar_text = f"{current}/{total} ({percent}%)"
      if prefix:
        bar_text = f"{prefix}: {bar_text}"
      self.progress_bar.setFormat(bar_text)
    else:
      self.progress_bar.setRange(0, 0)
      prefix = self._progress_prefix.strip()
      bar_text = f"{current}"
      if prefix:
        bar_text = f"{prefix}: {bar_text}"
      self.progress_bar.setFormat(bar_text)

    display_text = progress.path or ""
    if not display_text and force:
      display_text = self._progress_prefix.strip()
    # Avoid long paths expanding the UI: elide (omit) the middle of very long
    # paths for display while preserving the full path in a tooltip.
    if display_text:
      # Determine available width for the label. If widget isn't laid out
      # yet, fall back to a reasonable default.
      avail = self.progress_label.width() or max(400, self.width() - 120)
      # Reserve a small margin for padding and avoid negative width.
      elide_width = max(50, avail - 24)
      elided = self.progress_label.fontMetrics().elidedText(
        display_text,
        Qt.TextElideMode.ElideMiddle,
        elide_width,
      )
    else:
      elided = ""

    self.progress_label.setVisible(bool(display_text))
    self.progress_label.setText(elided)
    # Always expose full path in tooltip for copy/paste or full view.
    self.progress_label.setToolTip(display_text)

  def _start_progress(
    self,
    *,
    label: str,
    total: int | None,
    cancel_handler: Callable[[], None] | None,
  ) -> None:
    self._progress_prefix = label
    self.progress_container.setVisible(True)
    if total and total > 0:
      self.progress_bar.setRange(0, total)
      self.progress_bar.setValue(0)
    else:
      self.progress_bar.setRange(0, 0)
    prefix = label.strip()
    self.progress_bar.setFormat(prefix)
    self._last_progress_update = 0.0
    self._pending_progress = None
    if self._progress_flush_timer.isActive():
      self._progress_flush_timer.stop()
    if self._preview_buffer_timer.isActive():
      self._preview_buffer_timer.stop()
    self._preview_update_buffer.clear()
    self.progress_label.clear()
    self.progress_label.setToolTip("")
    self.progress_label.setVisible(False)
    self._set_cancel_handler(cancel_handler)

  def _finish_progress(self) -> None:
    self._flush_preview_buffer()
    self.progress_container.setVisible(False)
    self.progress_label.clear()
    self.progress_label.setToolTip("")
    self.progress_label.setVisible(False)
    self.progress_bar.setValue(0)
    self.progress_bar.setFormat("")
    self._progress_prefix = ""
    self._set_cancel_handler(None)
    self._last_progress_update = 0.0
    self._pending_progress = None
    if self._progress_flush_timer.isActive():
      self._progress_flush_timer.stop()
    if self._preview_buffer_timer.isActive():
      self._preview_buffer_timer.stop()

  def _set_cancel_handler(self, handler: Callable[[], None] | None) -> None:
    self._progress_cancel_handler = handler
    has_handler = handler is not None
    self.progress_cancel_btn.setVisible(has_handler)
    self.progress_cancel_btn.setEnabled(has_handler)

  def _handle_progress_cancel(self) -> None:
    if self._progress_cancel_handler:
      self.progress_cancel_btn.setEnabled(False)
      self._progress_cancel_handler()

  def _request_preview_cancel(self) -> None:
    self._cancel_preview = True

  def _request_apply_cancel(self) -> None:
    self._cancel_apply = True

  def _finalize_preview(self) -> None:
    cancelled = self._cancel_preview
    self._preview_running = False
    self._cancel_preview = False
    self._preview_iterator = None
    self._preview_runnable = None
    self._flush_pending_progress()
    self._flush_preview_buffer()
    self._finish_progress()
    self._set_controls_enabled(enabled=True)
    if self._worker_error:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Critical)
      msg_box.setWindowTitle(Translations["paths_to_fields.title"])
      msg_box.setText("Paths to Fields worker failed")
      msg_box.setInformativeText(self._worker_error)
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      self._worker_error = None
      return
    if not self._preview_results and not cancelled:
      self.preview_area.setPlainText(Translations["paths_to_fields.msg.no_matches"])

  def _finalize_apply(self) -> None:
    self._apply_running = False
    self._apply_iterator = None
    self._apply_runnable = None
    self._flush_pending_progress()
    self._flush_preview_buffer()
    self._finish_progress()
    self._set_controls_enabled(enabled=True)
    if self._worker_error:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Critical)
      msg_box.setWindowTitle(Translations["paths_to_fields.title"])
      msg_box.setText("Paths to Fields worker failed")
      msg_box.setInformativeText(self._worker_error)
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      self._worker_error = None
      self._cancel_apply = False
      self._apply_match_count = 0
      return
    if self._apply_match_count == 0 and not self._cancel_apply:
      msg_box = QMessageBox()
      msg_box.setIcon(QMessageBox.Icon.Information)
      msg_box.setWindowTitle(Translations["paths_to_fields.title"])
      msg_box.setText(Translations["paths_to_fields.msg.no_matches"])
      msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)
      msg_box.exec_()
      self._cancel_apply = False
      return
    self._apply_match_count = 0
    self._cancel_apply = False
    self.close()
    with suppress(Exception):
      self.driver.main_window.preview_panel.set_selection(
        self.driver.selected,
        update_preview=False,
      )

  def _set_controls_enabled(self, *, enabled: bool) -> None:
    self.preview_btn.setEnabled(enabled)
    self.apply_btn.setEnabled(enabled)
    self.add_map_btn.setEnabled(enabled)
    self.pattern_edit.setEnabled(enabled)
    self.filename_only_cb.setEnabled(enabled)
    self.allow_existing_cb.setEnabled(enabled)
    for i in range(self.map_v.count()):
      widget = self.map_v.itemAt(i).widget()
      if isinstance(widget, _MappingRow):
        widget.setEnabled(enabled)

  def _handle_progress_flush_timeout(self) -> None:
    if self._pending_progress is not None:
      self._update_progress(self._pending_progress, force=True)
    if self._preview_update_buffer and not self._preview_buffer_timer.isActive():
      self._flush_preview_buffer()

  def _handle_worker_error(self, error: object) -> None:
    # Keep a concise traceback so failure cause is visible to users/developers.
    if isinstance(error, BaseException):
      self._worker_error = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
      )[-3000:]
    else:
      self._worker_error = str(error)
