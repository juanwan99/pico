import { v5 as uuidv5 } from 'uuid';

/** Stable LibreChat reply id used by both the mobile importer and the task bar. */
export function mobileReplyId(runId) {
  return uuidv5(`${runId}:assistant`, uuidv5.URL);
}
