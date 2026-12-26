import assert from "node:assert/strict";
import test from "node:test";
import {validateModel} from "../agent_manage/adapters/dsh/v0_2_2_rc1/model.mjs";

const policy = {id:"flash", api:"openai-completions", baseUrl:"https://shop.invalid/v1"};

test("the model budget matches OpenClaw Chat2 and is never silently exceeded", () => {
  const alternatives = n => Array.from({length:n}, (_, i) => ({id:`m${i}`}));
  assert.equal(validateModel({...policy, alternatives:alternatives(511)}).catalog.length, 512);
  assert.throws(()=>validateModel({...policy, alternatives:alternatives(512)}), /Invalid model catalog/);
});

test("native models keep their own context window and the separate output budget", () => {
  const p = validateModel({...policy, contextWindow:1000000, maxTokens:512,
    alternatives:[{id:"large",contextWindow:1050000},{id:"small",contextWindow:8192},{id:"unknown"}]});
  assert.deepEqual(p.catalog.map(m=>[m.contextWindow,m.maxTokens]),
    [[1000000,512],[1050000,512],[8192,512],[32768,512]]);
  assert.equal(validateModel(policy).contextWindow,32768);
  for (const bad of [true,0,1.25,"1000000",Number.MAX_SAFE_INTEGER+1]) {
    assert.throws(()=>validateModel({...policy, alternatives:[{id:"bad",contextWindow:bad}]}));
  }
});
