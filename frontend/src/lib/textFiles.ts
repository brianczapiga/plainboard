/** Which attachments open in the built-in text view (#277): plain text by type or name, not too large. */

export interface TextFileRef {
  filename: string;
  content_type: string;
  size?: number;
}

/** Larger files are downloaded as before: the view would get slow and nobody reads that much in it. */
export const MAX_TEXT_BYTES = 1024 * 1024;

const TEXT_SUFFIX =
  /\.(txt|text|log|out|err|md|markdown|rst|adoc|org|tex|csv|tsv|json|jsonl|ndjson|geojson|ya?ml|toml|ini|cfg|conf|config|env|properties|xml|html?|css|scss|sass|less|js|mjs|cjs|jsx|ts|mts|cts|tsx|vue|svelte|py|rb|go|rs|java|kt|kts|scala|groovy|gradle|c|h|cc|cpp|hpp|cs|php|swift|lua|pl|r|sh|bash|zsh|fish|ps1|bat|cmd|sql|graphql|gql|proto|tf|hcl|diff|patch|lock|gitignore|dockerignore|editorconfig|srt|vtt)$/i;
const TEXT_NAME = /(^|\/)(dockerfile|makefile|procfile|gemfile|readme|license|changelog|containerfile)$/i;
const TEXT_TYPE = /^(text\/|application\/(json|xml|toml|yaml|x-yaml|javascript|x-javascript|ecmascript|x-sh|x-shellscript|sql|graphql|x-ndjson|x-httpd-php|x-python)\b|application\/[\w.-]+\+(json|xml|yaml)\b)/i;

export const isMarkdownFile = (file: TextFileRef) => /\.(md|markdown)$/i.test(file.filename) || file.content_type.startsWith("text/markdown");

export function isTextFile(file: TextFileRef): boolean {
  if (file.size !== undefined && file.size > MAX_TEXT_BYTES) return false;
  return TEXT_TYPE.test(file.content_type) || TEXT_SUFFIX.test(file.filename) || TEXT_NAME.test(file.filename);
}

/** A NUL byte near the start: binary data under a text name (UTF-16 included), shown as a download instead. */
export const looksBinary = (text: string) => text.slice(0, 8192).includes("\u0000");
