export async function resolve(specifier, context, nextResolve) {
  if (specifier === "twisted") {
    return { url: new URL("./riot.mjs", import.meta.url).href, shortCircuit: true };
  }
  return nextResolve(specifier, context);
}
