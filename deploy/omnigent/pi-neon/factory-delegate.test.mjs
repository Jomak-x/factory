import assert from "node:assert/strict";
import test from "node:test";
import { delegationTool } from "./factory-delegate.mjs";

const route = { baseUrl: "http://127.0.0.1:8783/v1", apiKey: "fixture-key", model: "fixture-model" };
const context = { model: { provider: "neon", id: route.model } };
const task = (question) => ({ question, evidence: `evidence for ${question}` });

function stream(text) {
  const event = { choices: [{ delta: { content: text } }] };
  const receipt = { usage: { prompt_tokens: 14, completion_tokens: 3 }, choices: [] };
  return new Response(`data: ${JSON.stringify(event)}\n\ndata: ${JSON.stringify(receipt)}\n\ndata: [DONE]\n\n`,
    { headers: { "content-type": "text/event-stream; charset=utf-8" } });
}

test("independent Pi delegates run concurrently on the exact capped route", async () => {
  const requests = [];
  let release;
  const bothStarted = new Promise(resolve => { release = resolve; });
  const tool = delegationTool(route, async (url, options) => {
    assert.equal(url, route.baseUrl + "/chat/completions");
    assert.equal(options.headers.Authorization, "Bearer fixture-key");
    const body = JSON.parse(options.body);
    assert.equal(body.model, route.model);
    assert.equal(body.max_tokens, 512);
    assert.equal(body.stream, true);
    assert.equal(body.tools, undefined);
    assert.deepEqual(body.messages.map(({ role }) => role), ["system", "user"]);
    const question = JSON.parse(body.messages[1].content).question;
    requests.push(question);
    if (requests.length === 2) release();
    await bothStarted;
    return stream(`Result for ${question}`);
  });
  const result = await tool.execute("id", { tasks: [task("Test gap"), task("Existing API")] }, undefined, undefined, context);
  assert.deepEqual(requests, ["Test gap", "Existing API"]);
  assert.match(result.content[0].text, /Result for Test gap\nReported usage: 14 input, 3 output/);
  assert.deepEqual(result.details.delegates, [{ input: 14, output: 3 }, { input: 14, output: 3 }]);
  await assert.rejects(tool.execute("id", { tasks: [task("X"), task("Y")] }, undefined, undefined, context),
    /remaining delegation slots/);
  await assert.rejects(tool.execute("id", { tasks: [task("X")] }, undefined, undefined,
    { model: { provider: "neon", id: "another-model" } }), /outside this Factory lease/);
  assert.equal(requests.length, 2);
});

test("a gateway denial makes one request and leaves the primary worker able to continue", async () => {
  let count = 0;
  const tool = delegationTool(route, async () => {
    count++;
    return new Response("fixture-private-error", { status: 429 });
  });
  const result = await tool.execute("id", { tasks: [task("Small question")] }, undefined, undefined, context);
  assert.equal(count, 1);
  assert.match(result.content[0].text, /Continue with available evidence/);
  assert.doesNotMatch(result.content[0].text, /fixture-private-error/);
});

test("duplicate questions consume neither paid requests nor delegation slots", async () => {
  let count = 0;
  const tool = delegationTool(route, async () => {
    count++;
    return stream("Independent finding");
  });
  await assert.rejects(tool.execute("id", { tasks: [task("Which   test?"), task(" which test? ")] },
    undefined, undefined, context), /distinct question/);
  assert.equal(count, 0);
  await tool.execute("id", { tasks: [task("Test"), task("Source"), task("Failure")] },
    undefined, undefined, context);
  assert.equal(count, 3);
});


test("repeated and cancelled questions do not consume another paid request", async () => {
  const requests = [];
  const tool = delegationTool(route, async (_url, options) => {
    requests.push(JSON.parse(options.body).messages[1].content);
    return stream("Independent finding");
  });
  const ask = (questions, signal) => tool.execute("id", { tasks: questions.map(task) }, signal, undefined, context);
  await ask(["Review check results"]);
  await assert.rejects(ask(["  review CHECK   results", "new question"]), /distinct question/);
  await assert.rejects(ask(["Cancelled"], AbortSignal.abort()), { name: "AbortError" });
  await ask(["Find fixtures", "Trace caller"]);
  assert.deepEqual(requests.map(request => JSON.parse(request).question),
    ["Review check results", "Find fixtures", "Trace caller"]);
});
