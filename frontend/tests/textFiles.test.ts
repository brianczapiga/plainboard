// Which attachments open in the text view (#277). Run: npm test (Node strips the types).
import assert from "node:assert/strict";
import { test } from "node:test";
import { isMarkdownFile, isTextFile, looksBinary, MAX_TEXT_BYTES } from "../src/lib/textFiles.ts";

test("text files open by type or name, other files and large ones do not", () => {
  const f = (filename: string, content_type = "application/octet-stream", size?: number) => ({ filename, content_type, size });
  for (const name of ["run.log", "data.json", "conf.YAML", "table.csv", "app.ini", "nginx.conf", "main.py", "Dockerfile", ".env"]) assert.ok(isTextFile(f(name)), name);
  assert.ok(isTextFile(f("noext", "text/plain")));
  assert.ok(isTextFile(f("x", "application/vnd.api+json")));
  for (const name of ["shot.png", "archive.zip", "doc.pdf", "app.exe"]) assert.ok(!isTextFile(f(name)), name);
  assert.ok(!isTextFile(f("huge.log", "text/plain", MAX_TEXT_BYTES + 1)));
  assert.ok(isTextFile(f("small.log", "text/plain", 10)));
  assert.ok(isMarkdownFile(f("notes.md")) && !isMarkdownFile(f("run.log", "text/plain")));
  assert.ok(looksBinary("PK\u0003\u0004\u0000") && !looksBinary("2026-12-20 INFO started\n"));
});
