# Regex backtracking

Check ID: `regex-backtracking`. SEV-1 to SEV-3.

Load this file when the diff adds or changes a regex, or when new code calls
a function from `re`. Python's `re` module is a backtracking engine. It gives
no linear-time guarantee.

## `regex-backtracking`: super-linear matching on unbounded input

- **Pattern:** a regex lets a failed match restart from many positions, and
  each restart rescans the rest of the input. Shapes to look for:
  - nested quantifiers, such as `(a+)+` or `[\w=-]+\.[\w=-]+` where the
    classes overlap;
  - alternatives joined by `.+` or `.*`;
  - a lazy group `.*?` that can cross the next separator;
  - an unanchored greedy run before a literal, such as `\s*\[...\]$`, which
    `re.sub()` and `re.search()` retry from each position of the run.
- **Expensive when:** both conditions hold:
  1. The input length is unbounded or comes from outside ddtrace: stderr, log
     messages with formatted tracebacks, URLs, header values, request data,
     IAST evidence values, test node IDs.
  2. The pattern has one of the shapes above.

  A low call rate does not cap this cost. One call on one long input can take
  seconds. This is the exception to "a real pattern on a cold path is not a
  finding" ([posture.md](../posture.md#lessons-from-evaluation)).
- **Confidence:** flag-with-confidence when both conditions hold and you can
  name an input that triggers the slow case. Verify with a timing test on a
  long input, as the fixes did (#22215 bounds 40,000 spaces followed by `x`
  at 1 s).
- **Severity:** SEV-1 when an attacker can control the input on a request
  path (IAST redaction, #22016). SEV-2 for other external input. SEV-3 when
  ddtrace builds the input and its length has a natural bound.
- **Fix:** anchor the pattern so a match cannot start in the middle of a run
  (#22215 adds the lookbehind `(?<!\s)`). Replace the regex with `str.find`
  steps when only the order of parts matters (#22200 part 1). Use a class
  that stops at the separator, such as `[^/\n]*?` (#22200 part 2). Let a lazy
  group reach the end with `re.DOTALL` (#22200 part 3). Rewrite nested
  quantifiers as a tempered quantifier, and skip the regex for input over a
  length limit (#22016 redacts values over 32 KiB without matching). Compile
  the fixed pattern once at module level.
- **Not a finding:**
  - A string pattern passed to `re.sub()` or `re.match()` inside a function.
    The `re` module caches compiled patterns, so this is not a compile per
    call. Hoisting it saves a cache lookup, nothing more.
  - A regex over constant or short, bounded input.
- **Example (#22016):** the JWT branch of the default IAST redaction value
  pattern used overlapping quantifiers. Redacting a long evidence value could
  take super-linear time.

```diff
-        + r"ey[I-L][\w=-]+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?|[\-]{5}BEGIN[a-z\s]+PRIVATE\sKEY"
+        + r"ey[I-L](?:(?!ey[I-L][\w=-])[\w=-])+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?|[\-]{5}BEGIN[a-z\s]+PRIVATE\sKEY"

-        return bool(self._value_pattern.search(value))
+        return len(value) > MAX_REDACTION_VALUE_LENGTH or bool(self._value_pattern.search(value))
```
