// Reads a JSON array of strings on stdin, prints their token counts (o200k_base).
const { encode } = require('gpt-tokenizer/encoding/o200k_base');
const texts = JSON.parse(require('fs').readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(texts.map((t) => encode(t).length)));
