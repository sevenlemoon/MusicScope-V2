const fs = require('node:fs');
const path = require('node:path');

const handlerProps = [
  'onClick', 'onClickCapture', 'onChange', 'onInput', 'onSubmit', 'onKeyDown',
  'onPointerDown', 'onPointerMove', 'onPointerUp', 'onDrop', 'onDragStart',
];

function isNextDomComponent(ts, checker, tagName) {
  const declaration = checker.getSymbolAtLocation(tagName)?.declarations?.[0];
  if (!declaration) return false;
  let importedFrom;
  if (ts.isImportClause(declaration)) {
    importedFrom = declaration.parent.moduleSpecifier;
  } else if (ts.isImportSpecifier(declaration) && (declaration.propertyName ?? declaration.name).text === 'default') {
    importedFrom = declaration.parent.parent.parent.moduleSpecifier;
  }
  return importedFrom && ts.isStringLiteral(importedFrom) &&
    (importedFrom.text === 'next/link' || importedFrom.text === 'next/image');
}

function unwrapExpression(ts, expression) {
  while (ts.isParenthesizedExpression(expression) || ts.isAsExpression(expression) ||
    ts.isNonNullExpression(expression) || ts.isSatisfiesExpression(expression)) {
    expression = expression.expression;
  }
  return expression;
}

function localDefinition(ts, checker, expression) {
  expression = unwrapExpression(ts, expression);
  if (!ts.isIdentifier(expression)) return undefined;
  const declaration = checker.getSymbolAtLocation(expression)?.valueDeclaration;
  if (!declaration || declaration.getSourceFile() !== expression.getSourceFile()) return undefined;
  if (ts.isFunctionDeclaration(declaration) && declaration.body) return declaration;
  if (ts.isVariableDeclaration(declaration) && declaration.initializer &&
    (declaration.parent.flags & ts.NodeFlags.Const)) return declaration;
  return undefined;
}

function handlerLocation(ts, checker, properties) {
  // A later spread might override an explicit handler. In that case keep the JSX location.
  const lastSpread = properties.findLastIndex(ts.isJsxSpreadAttribute);
  const explicit = properties.slice(lastSpread + 1).filter(ts.isJsxAttribute);
  for (const name of handlerProps) {
    const attribute = explicit.find((item) => ts.isIdentifier(item.name) && item.name.text === name);
    const initializer = attribute?.initializer;
    if (!initializer || !ts.isJsxExpression(initializer) || !initializer.expression) continue;
    const expression = unwrapExpression(ts, initializer.expression);
    if (ts.isArrowFunction(expression) && !ts.isBlock(expression.body)) {
      let body = unwrapExpression(ts, expression.body);
      if (ts.isVoidExpression(body)) body = unwrapExpression(ts, body.expression);
      if (ts.isCallExpression(body)) return localDefinition(ts, checker, body.expression) ?? expression;
    }
    return localDefinition(ts, checker, expression) ?? expression;
  }
  return undefined;
}

module.exports = function defenseSourceLoader(source) {
  const { webRoot, pickerScript } = this.getOptions();
  const webRelative = path.relative(webRoot, this.resourcePath).split(path.sep).join('/');
  const projectRelative = `apps/web/${webRelative}`;
  const ts = require(require.resolve('typescript', { paths: [webRoot] }));
  const filename = this.resourcePath.split(path.sep).join('/');
  const file = ts.createSourceFile(filename, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);

  // Bind this file's symbols to resolve shadowed names without loading or checking the project.
  const options = { noLib: true, noResolve: true, types: [], jsx: ts.JsxEmit.Preserve };
  const host = ts.createCompilerHost(options);
  host.getSourceFile = (filename) => filename === file.fileName ? file : undefined;
  const checker = ts.createProgram([file.fileName], options, host).getTypeChecker();
  const location = (node) => {
    const { line, character } = file.getLineAndCharacterOfPosition(node.getStart(file));
    return `${projectRelative}:${line + 1}:${character + 1}`;
  };

  const edits = [];
  const visit = (node) => {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      const { tagName, attributes } = node;
      if (ts.isIdentifier(tagName) && (/^[a-z]/.test(tagName.text) || isNextDomComponent(ts, checker, tagName))) {
        const existing = new Set(attributes.properties.filter(ts.isJsxAttribute).map((attr) => attr.name.getText(file)));
        const additions = [];
        if (!existing.has('data-defense-source')) additions.push(`data-defense-source="${location(node)}"`);
        if (!existing.has('data-defense-handler')) {
          const handler = handlerLocation(ts, checker, attributes.properties);
          if (handler) {
            additions.push(`data-defense-handler="${location(handler)}"`);
            if ((ts.isFunctionDeclaration(handler) || ts.isVariableDeclaration(handler)) &&
              handler.name && ts.isIdentifier(handler.name)) {
              additions.push(`data-defense-handler-name={${JSON.stringify(handler.name.text)}}`);
            }
          }
        }
        if (additions.length) edits.push({ at: attributes.end, text: ` ${additions.join(' ')}` });
      }
    }
    if (webRelative === 'app/layout.tsx' && ts.isJsxElement(node) &&
      ts.isIdentifier(node.openingElement.tagName) && node.openingElement.tagName.text === 'body') {
      this.addDependency(pickerScript);
      const picker = fs.readFileSync(pickerScript, 'utf8').replace(/<\/script/gi, (token) => token.replace('/', '\\/'));
      edits.push({
        at: node.openingElement.end,
        text: `<script id="musicscope-defense-source-picker" dangerouslySetInnerHTML={{ __html: ${JSON.stringify(picker)} }} />`,
      });
    }
    ts.forEachChild(node, visit);
  };
  visit(file);

  // Insert from the end so every recorded offset refers to unchanged source text.
  for (const edit of edits.sort((first, second) => second.at - first.at)) {
    source = source.slice(0, edit.at) + edit.text + source.slice(edit.at);
  }
  return source;
};
