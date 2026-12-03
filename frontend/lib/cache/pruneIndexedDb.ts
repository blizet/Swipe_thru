/** Remove stale browser cache rows without reading their potentially large payloads. */
export function pruneIndexedDb(
  db: IDBDatabase,
  storeName: string,
  scope: string,
  maxEntries: number,
  ttlForKey: (key: string) => number,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readwrite");
    const store = tx.objectStore(storeName);
    const cursorRequest = store.index("fetchedAt").openKeyCursor();
    const retained: IDBValidKey[] = [];
    const now = Date.now();

    cursorRequest.onsuccess = () => {
      const cursor = cursorRequest.result;
      if (!cursor) {
        for (const key of retained.slice(0, Math.max(0, retained.length - maxEntries))) {
          store.delete(key);
        }
        return;
      }
      const key = String(cursor.primaryKey);
      const age = now - Number(cursor.key);
      if (
        !key.startsWith(`${scope}::`) ||
        !Number.isFinite(age) ||
        age < 0 ||
        age >= ttlForKey(key)
      ) {
        store.delete(cursor.primaryKey);
      } else {
        retained.push(cursor.primaryKey);
      }
      cursor.continue();
    };
    cursorRequest.onerror = () => reject(cursorRequest.error);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}
