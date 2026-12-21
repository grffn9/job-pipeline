// Runs a one-shot page harness (tests/js/*_harness.js) many times in one Node process, so a
// test file starts Node once rather than once per test. Usage: node pool.js <harness>. Each line
// on stdin is one run's setup (the JSON the harness reads from its stdin); each line out is
// {out, err, code}: what that run wrote to stdout and stderr, and the exit code it would have had.
// Each run gets the harness's code afresh, wrapped in a function, so no state carries over from
// one run to the next.
"use strict";

const fs = require("node:fs");
const readline = require("node:readline");
const vm = require("node:vm");

const file = process.argv[2];
const harness = new vm.Script(`(function (require, process) {${fs.readFileSync(file, "utf8")}\n})`, {
  filename: file,
});
const load = harness.runInThisContext();

let current = null; // the run in progress: {out, err, finish}

function run(setup) {
  return new Promise((resolve) => {
    let out = "";
    let err = "";
    const finish = (code) => {
      if (current !== mine) return;
      current = null;
      resolve({ out, err, code });
    };
    const mine = { finish, fail: (e) => ((err += String(e && e.stack ? e.stack : e)), finish(1)) };
    current = mine;
    const fake = {
      stdin: (async function* () {
        yield setup;
      })(),
      stdout: {
        write(text) {
          out += text;
          // A harness writes its result once, at the end. Its process would then exit, unless
          // a rejection nothing handled ends it first: give one a moment to turn up.
          setImmediate(() => setImmediate(() => finish(0)));
          return true;
        },
      },
      stderr: {
        write(text) {
          err += text;
          return true;
        },
      },
      exit(code) {
        finish(code ?? 0);
      },
    };
    try {
      load(require, fake);
    } catch (e) {
      mine.fail(e);
    }
  });
}

process.on("unhandledRejection", (e) => current && current.fail(e));
process.on("uncaughtException", (e) => current && current.fail(e));

(async () => {
  const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of lines) {
    if (!line.trim()) continue;
    process.stdout.write(JSON.stringify(await run(line)) + "\n");
  }
})();
