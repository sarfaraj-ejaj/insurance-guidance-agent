// Contract check (D13 item 3): the calls in src/ against docs/api/{public,private,library}.openapi.json.
// Uses the TypeScript compiler we already have to read each call's method, path, query, JSON body type
// and response type; no validator package.
//   node tools/check-contract.mjs [--json FILE]
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, relative, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { jsonPath, makeReport, writeReport } from "./check-static.mjs";

const webRoot = fileURLToPath(new URL("..", import.meta.url));
const ts = createRequire(join(webRoot, "package.json"))("typescript");
const METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE"]);

export function loadSnapshots(dir = join(webRoot, "..", "..", "docs", "api")) {
  const read = (name) => JSON.parse(readFileSync(join(dir, `${name}.openapi.json`), "utf8"));
  return { public: read("public"), private: read("private"), library: read("library") };
}

function program(extraSources) {
  const config = ts.readConfigFile(join(webRoot, "tsconfig.json"), ts.sys.readFile).config;
  const parsed = ts.parseJsonConfigFileContent(config, ts.sys, webRoot);
  const extra = new Map(Object.entries(extraSources).map(([k, v]) => [resolve(webRoot, k).replaceAll("\\", "/"), v]));
  const host = ts.createCompilerHost(parsed.options);
  const original = host.getSourceFile.bind(host);
  host.getSourceFile = (name, version, ...rest) => (extra.has(name) ? ts.createSourceFile(name, extra.get(name), version, true) : original(name, version, ...rest));
  const exists = host.fileExists.bind(host);
  host.fileExists = (name) => extra.has(name) || exists(name);
  return ts.createProgram([...parsed.fileNames, ...extra.keys()], { ...parsed.options, noEmit: true }, host);
}

export function checkContract({ snapshots = loadSnapshots(), extraSources = {} } = {}) {
  const prog = program(extraSources);
  const checker = prog.getTypeChecker();
  const mismatches = new Set();
  const unverified = new Set();
  const calls = [];
  const files = prog.getSourceFiles().filter((f) => !f.isDeclarationFile && relative(webRoot, f.fileName).replaceAll("\\", "/").startsWith("src/"));

  const initializer = (id) => {
    const symbol = ts.isShorthandPropertyAssignment(id.parent) ? checker.getShorthandAssignmentValueSymbol(id.parent) : checker.getSymbolAtLocation(id);
    const d = symbol?.valueDeclaration;
    return d && ts.isVariableDeclaration(d) && d.parent.flags & ts.NodeFlags.Const ? d.initializer : undefined;
  };
  const pathOf = (e) => {
    if (ts.isStringLiteralLike(e)) return e.text;
    if (ts.isTemplateExpression(e)) return e.head.text + e.templateSpans.map((s) => (pathOf(s.expression) ?? "{}") + s.literal.text).join("");
    if (ts.isIdentifier(e)) {
      const init = initializer(e);
      return init ? pathOf(init) : undefined;
    }
    return undefined;
  };
  // A path held in a parameter (leave(path)): every value the same file passes to that function.
  const pathsOf = (e, file) => {
    const direct = pathOf(e);
    if (direct !== undefined) return [direct];
    const d = ts.isIdentifier(e) ? checker.getSymbolAtLocation(e)?.valueDeclaration : undefined;
    if (!d || !ts.isParameter(d) || !ts.isFunctionDeclaration(d.parent) || !d.parent.name) return [];
    const index = d.parent.parameters.indexOf(d);
    const out = [];
    const visit = (n) => {
      if (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && n.expression.text === d.parent.name.text && n.arguments[index]) out.push(pathOf(n.arguments[index]));
      ts.forEachChild(n, visit);
    };
    visit(file);
    return out.includes(undefined) ? [] : out;
  };
  const property = (obj, name) => obj?.properties.find((p) => p.name?.getText() === name);
  const valueOf = (p) => (ts.isShorthandPropertyAssignment(p) ? p.name : p.initializer);

  // ---- type against schema ------------------------------------------------------------------------
  function compare(type, schema, doc, where, dir, depth = 0) {
    if (depth > 8 || type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) return;
    let nullable = false;
    for (;;) {
      if (schema.$ref) schema = { ...doc.components.schemas[schema.$ref.split("/").pop()], ...(schema.default !== undefined ? { default: schema.default } : {}) };
      else if (schema.anyOf) {
        nullable ||= schema.anyOf.some((s) => s.type === "null");
        const rest = schema.anyOf.filter((s) => s.type !== "null");
        if (rest.length !== 1) return void unverified.add(`${where}: union schema`);
        schema = rest[0];
      } else break;
    }
    const all = type.isUnion() ? type.types : [type];
    const tsNull = all.some((t) => t.flags & ts.TypeFlags.Null);
    const parts = all.filter((t) => !(t.flags & (ts.TypeFlags.Null | ts.TypeFlags.Undefined)));
    const bad = (why) => void mismatches.add(`${where}: ${why}`);
    if (dir === "response" && nullable && !tsNull) bad("server may send null, the page type does not allow it");
    if (dir === "request" && tsNull && !nullable) bad("page may send null, the server does not accept it");
    const every = (flags, what) => {
      if (!parts.every((t) => t.flags & flags)) bad(`server says ${what}, page type is ${checker.typeToString(type)}`);
    };
    if (schema.enum) {
      if (parts.some((t) => t.flags & ts.TypeFlags.String)) return;
      const literals = parts.map((t) => t.value);
      if (dir === "response") for (const v of schema.enum) if (!literals.includes(v)) bad(`server value "${v}" is not in the page type`);
      if (dir === "request") for (const v of literals) if (!schema.enum.includes(v)) bad(`page value "${v}" is not accepted by the server`);
    } else if (schema.type === "string") every(ts.TypeFlags.StringLike, "string");
    else if (schema.type === "integer" || schema.type === "number") every(ts.TypeFlags.NumberLike, schema.type);
    else if (schema.type === "boolean") every(ts.TypeFlags.BooleanLike, "boolean");
    else if (schema.type === "array") {
      for (const t of parts) {
        if (!checker.isArrayType(t) && !checker.isTupleType(t)) bad("server says array");
        else if (schema.items && checker.isArrayType(t)) compare(checker.getIndexTypeOfType(t, ts.IndexKind.Number), schema.items, doc, `${where}[]`, dir, depth + 1);
      }
    } else if (schema.type === "object") {
      for (const t of parts) {
        const props = checker.getPropertiesOfType(t);
        if (!schema.properties) {
          if (props.length > 0) unverified.add(`${where}: the snapshot names no fields (free-form object)`);
          continue;
        }
        const sent = new Set();
        for (const p of props) {
          const name = p.getName();
          const optional = Boolean(p.flags & ts.SymbolFlags.Optional);
          const s = schema.properties[name];
          if (!optional) sent.add(name);
          if (!s) {
            bad(`.${name}: not in the ${dir} schema`);
            continue;
          }
          // Pydantic always serialises fields with a default, a null default or a list default.
          const alwaysThere = schema.required?.includes(name) || s.default !== undefined || s.type === "array" || s.anyOf?.some((x) => x.type === "null");
          if (dir === "response" && !optional && !alwaysThere) bad(`.${name}: the page needs it, the server schema does not (not required)`);
          compare(checker.getTypeOfSymbol(p), s, doc, `${where}.${name}`, dir, depth + 1);
        }
        if (dir === "request") for (const r of schema.required ?? []) if (!sent.has(r)) bad(`server requires "${r}", the page may omit it`);
      }
    }
  }

  const success = (op) => Object.entries(op.responses).find(([code]) => code.startsWith("2"));

  function operation(method, path, where) {
    const doc = path === "/v1/chat" ? snapshots.public : path.startsWith("/library/") ? snapshots.library : snapshots.private;
    const key = Object.keys(doc.paths).find((k) => k.replace(/\{[^}]*\}/g, "{}") === path);
    const op = key === undefined ? undefined : doc.paths[key][method.toLowerCase()];
    if (!op) mismatches.add(`${where}: no such operation in the snapshot`);
    return { doc, op };
  }

  function checkCall(node, file) {
    const [first, second, third] = node.arguments;
    if (!first || !second || !ts.isStringLiteral(first) || !METHODS.has(first.text)) return;
    const method = first.text;
    const at = `${relative(webRoot, file.fileName).replaceAll("\\", "/")}:${file.getLineAndCharacterOfPosition(node.pos).line + 1}`;
    const paths = pathsOf(second, file);
    if (paths.length === 0) return void mismatches.add(`${at}: ${method} path cannot be resolved`);
    for (const path of paths) checkOne(node, method, path, third, at);
  }

  function checkOne(node, method, path, third, at) {
    calls.push({ method, path, at });
    const where = `${method} ${path}`;
    const { doc, op } = operation(method, path, where);
    if (!op) return;

    let opts = third && ts.isIdentifier(third) ? initializer(third) : third;
    if (opts && !ts.isObjectLiteralExpression(opts)) opts = undefined;
    const query = property(opts, "query");
    const sent = query && ts.isObjectLiteralExpression(valueOf(query)) ? valueOf(query).properties.map((p) => p.name.getText()) : [];
    const known = (op.parameters ?? []).filter((p) => p.in === "query");
    for (const name of sent) if (!known.some((p) => p.name === name)) mismatches.add(`${where}: unknown query parameter "${name}"`);
    for (const p of known) if (p.required && !sent.includes(p.name)) mismatches.add(`${where}: required query parameter "${p.name}" is not sent`);

    const json = property(opts, "json");
    const bodySchema = op.requestBody?.content?.["application/json"]?.schema;
    if (json && !bodySchema) mismatches.add(`${where}: the page sends JSON, the server takes none`);
    else if (json) compare(checker.getTypeAtLocation(valueOf(json)), bodySchema, doc, `${where} request`, "request");
    else if (bodySchema && op.requestBody.required) mismatches.add(`${where}: the server needs a JSON body`);

    const typeArg = node.typeArguments?.[0];
    if (!typeArg) return;
    const [status, response] = success(op);
    const schema = response.content?.["application/json"]?.schema;
    if (typeArg.kind === ts.SyntaxKind.VoidKeyword) {
      if (schema) mismatches.add(`${where}: the page expects no body, the server sends one (${status})`);
    } else if (!schema) mismatches.add(`${where}: the page expects a body, the server sends none`);
    else compare(checker.getTypeFromTypeNode(typeArg), schema, doc, `${where} response`, "response");
  }

  for (const file of files) {
    const visit = (node) => {
      if (ts.isCallExpression(node)) checkCall(node, file);
      ts.forEachChild(node, visit);
    };
    visit(file);
  }

  // The stream's `final` event is the same ChatResponse; its call carries no type argument.
  const types = files.find((f) => f.fileName.endsWith("src/api/types.ts"));
  const chat = types.statements.find((s) => ts.isTypeAliasDeclaration(s) && s.name.text === "ChatResponse");
  const { doc, op } = operation("POST", "/v1/private/chat", "POST /v1/private/chat");
  if (op) compare(checker.getTypeAtLocation(chat.name), success(op)[1].content["application/json"].schema, doc, "POST /v1/private/chat final", "response");

  const used = new Set(calls.map((c) => `${c.method} ${c.path}`));
  const unused = Object.values(snapshots)
    .flatMap((d) => Object.entries(d.paths).flatMap(([p, ops]) => Object.keys(ops).map((m) => `${m.toUpperCase()} ${p.replace(/\{[^}]*\}/g, "{}")}`)))
    .filter((k) => !used.has(k));
  return { mismatches: [...mismatches], unverified: [...unverified], unused: [...new Set(unused)], calls };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const r = checkContract();
  console.info(`web_contract_mismatch_count=${r.mismatches.length} (${r.calls.length} calls checked)`);
  for (const m of r.mismatches) console.error(`mismatch: ${m}`);
  for (const m of r.unverified) console.info(`not verifiable: ${m}`);
  for (const m of r.unused) console.info(`route the page never calls: ${m}`);
  const out = jsonPath(process.argv);
  const gate = "web_contract_mismatch_count";
  if (out) writeReport(out, makeReport("check-contract", { [gate]: r.mismatches.length }, { [gate]: r.calls.length }));
  process.exit(r.mismatches.length === 0 ? 0 : 1);
}
