// webui.html 里的转义函数：jsAttr 要能安全放进 onclick="fn('...')"
// 用法：node tests/test_webui_js.cjs
const fs = require("fs");
const path = require("path");

const html = fs.readFileSync(
  path.join(__dirname, "..", "webui.html"), "utf8");

function grab(name) {
  const re = new RegExp("function " + name + "\\([^)]*\\) \\{[\\s\\S]*?\\n\\}", "m");
  const m = html.match(re);
  if (!m) throw new Error("没找到函数 " + name);
  return m[0];
}

const code = [grab("esc"), grab("jsq"), grab("jsAttr")].join("\n");
const factory = new Function(code + "; return { esc, jsq, jsAttr };");
const { esc, jsq, jsAttr } = factory();

const fails = [];
function check(name, cond, extra) {
  console.log((cond ? "ok   " : "FAIL ") + name + (extra ? "  [" + extra + "]" : ""));
  if (!cond) fails.push(name);
}

// 模拟浏览器：先把属性里的实体解码，再把 onclick 内容当 JS 解析
function decodeAttr(s) {
  return s.replace(/&quot;/g, '"').replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
}
function runOnclick(value) {
  const attr = jsAttr(value);
  const js = decodeAttr(`del('${attr}')`);
  let got = null;
  const fn = new Function("del", "return " + js + ";");
  fn((x) => { got = x; });
  return got;
}

const samples = ["普通名字", "a'b", 'a"b', "a\\b", "a&b", "<tag>",
                 "o'clock 的圈子", "换\n行"];
for (const s of samples) {
  let ok = false, got = null;
  try { got = runOnclick(s); ok = got === s; } catch (e) { got = "ERR " + e.message; }
  check("jsAttr 往返:" + JSON.stringify(s), ok, JSON.stringify(got));
}

// 老写法（esc）确实会坏——留着当反例，证明这个测试有牙
const broken = decodeAttr(`del('${esc("o'clock")}')`);
let broke = false;
try { new Function("del", "return " + broken + ";"); } catch (e) { broke = true; }
check("反例：esc 进 onclick 会语法错", broke, broken.slice(0, 40));

// 属性里不能出现裸双引号
check("jsAttr 不产生裸双引号", !jsAttr('a"b').includes('"'));

console.log();
if (fails.length) {
  console.log("FAILED " + fails.length + ": " + fails.join(", "));
  process.exit(1);
}
console.log("ALL OK");
