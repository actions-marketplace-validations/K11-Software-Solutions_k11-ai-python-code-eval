"""Bind declared Python call shapes against source signatures without importing them."""

import ast
from inspect import Parameter, Signature


def declared_signature(tree, name):
    functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name == name]
    # Aliases, conditional definitions and decorated callables need a runtime contract test.
    bindings = []
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if statement.name == name and statement not in functions:
                bindings.append(statement)
            continue
        bindings.extend(node for node in ast.walk(statement) if (
            isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)) or
            isinstance(node, ast.alias) and (node.name == "*" or (node.asname or node.name.split(".")[0]) == name) or
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name
        ))
    if bindings or len(functions) > 1 or (functions and functions[0].decorator_list):
        return None, "definition is dynamic, decorated or ambiguous"
    if not functions:
        return None, None
    node = functions[0]
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    first_optional = len(positional) - len(args.defaults)
    params = [Parameter(arg.arg, Parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else
                        Parameter.POSITIONAL_OR_KEYWORD,
                        default=None if index >= first_optional else Parameter.empty)
              for index, arg in enumerate(positional)]
    if args.vararg:
        params.append(Parameter(args.vararg.arg, Parameter.VAR_POSITIONAL))
    params.extend(Parameter(arg.arg, Parameter.KEYWORD_ONLY, default=Parameter.empty if default is None else None)
                  for arg, default in zip(args.kwonlyargs, args.kw_defaults))
    if args.kwarg:
        params.append(Parameter(args.kwarg.arg, Parameter.VAR_KEYWORD))
    return (Signature(params), isinstance(node, ast.AsyncFunctionDef)), None


def binds(signature, call):
    keywords = dict.fromkeys(call["keywords"])
    params = signature.parameters
    if any(param.kind == Parameter.VAR_KEYWORD for param in params.values()):
        # A keyword named like a positional-only parameter belongs to **kwargs.
        keywords = {name: value for name, value in keywords.items()
                    if name not in params or params[name].kind != Parameter.POSITIONAL_ONLY}
    try:
        signature.bind(*([None] * call["positional"]), **keywords)
    except TypeError as exc:
        return str(exc)
    return None
