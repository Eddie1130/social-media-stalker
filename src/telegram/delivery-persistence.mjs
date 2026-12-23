import fs from 'node:fs';
import path from 'node:path';
import { atomic, syncDirectory } from '../shared/error-monitor.mjs';

export function persistDelivery(file, state) {
  const dir = path.dirname(file);
  atomic(file, state);
  syncDirectory(dir);
  const marker = file + '.required';
  if (!fs.existsSync(marker)) {
    fs.writeFileSync(marker, 'required', { flag: 'wx', mode: 0o600, flush: true });
    syncDirectory(dir);
  }
}

// Only beforeRequest can prove the broker has not been authorized to send.
export function prepareDelivery(record, persist, marker = true) {
  record.inflight = marker;
  try { persist(); }
  catch (error) {
    // rename may have succeeded before directory fsync failed. Compensate
    // synchronously, before IPC can report the failure or a later flush can fail.
    delete record.inflight;
    try { persist(); }
    catch (rollbackError) {
      throw new AggregateError([error, rollbackError], 'DELIVERY_PREPARE_ROLLBACK_FAILED', { cause: error });
    }
    throw error;
  }
}
