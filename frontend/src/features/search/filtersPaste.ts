/** Whether SQL that failed to run reads as a Filters search pasted into the SQL tab (owner,
 * 2026-11-18): anything that does not start the way a query starts. Only asked after the
 * server refused it, so a working query is never second-guessed; a refused statement
 * (`DROP ...`) keeps its own message beside the offer (review of 692). */
const QUERY_START =
  /^(select|with|from|values|table|summarize|pivot|unpivot|describe|show|explain)(?![\w$])|^\(/i;
const COMMENTS = /^(\s*(--[^\n]*(\n|$)|\/\*[\s\S]*?\*\/))*\s*/;

export function looksLikeFilters(sql: string): boolean {
  const body = sql.replace(COMMENTS, "").trim();
  return body.length > 0 && !QUERY_START.test(body);
}

/** The guard's refusal of a statement it recognized: shown with the offer, never hidden. */
export function isStatementRefusal(message: string): boolean {
  return message.startsWith("Statement not allowed");
}
