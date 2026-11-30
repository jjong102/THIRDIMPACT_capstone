import { useEffect, useRef } from "react";

import { fetchMoveUi, putMoveUi } from "../services/moveUi";
import {
  loadWardScents,
  normalizeWardScents,
  saveWardScents,
  wardScentsFingerprint,
} from "../utils/wardStorage";

const POLL_MS = 1000;
const EMPTY = wardScentsFingerprint({});

/**
 * 와드에 정해 둔 향은 브라우저 localStorage 에만 있으면 그 PC 에서만 바뀐다.
 * 서버(/api/nav/ui wardScents)에 두고, 열린 화면은 받아서 와드 오른쪽 이름표를 다시 그린다.
 */
export default function useWardScentSync() {
  const lastFpRef = useRef(null);
  const lastRevRef = useRef(0);
  const applyingRef = useRef(false);
  const pushingRef = useRef(false);
  const hydratedRef = useRef(false);
  const dirtyRef = useRef(false);
  const initialFpRef = useRef(wardScentsFingerprint(loadWardScents()));

  useEffect(() => {
    let cancelled = false;

    const push = async (scents) => {
      if (pushingRef.current) return;
      pushingRef.current = true;
      try {
        const normalized = normalizeWardScents(scents);
        const result = await putMoveUi({ wardScents: normalized });
        const savedFp = wardScentsFingerprint(result?.state?.wardScents);
        const rev = Number(result?.state?.rev) || 0;
        if (rev > lastRevRef.current) lastRevRef.current = rev;
        if (savedFp !== wardScentsFingerprint(normalized)) return;
        if (!cancelled) lastFpRef.current = savedFp;
      } catch {
        // 다음 조회에서 다시 보낸다
      } finally {
        pushingRef.current = false;
      }
    };

    const applyRemote = (remote) => {
      const remoteFp = wardScentsFingerprint(remote);
      if (remoteFp === wardScentsFingerprint(loadWardScents())) {
        lastFpRef.current = remoteFp;
        return;
      }
      applyingRef.current = true;
      lastFpRef.current = remoteFp;
      saveWardScents(normalizeWardScents(remote));
    };

    const onLocal = () => {
      if (applyingRef.current) {
        applyingRef.current = false;
        return;
      }
      const localFp = wardScentsFingerprint(loadWardScents());
      if (!hydratedRef.current) {
        if (localFp !== initialFpRef.current) dirtyRef.current = true;
        return;
      }
      if (localFp === lastFpRef.current) return;
      void push(loadWardScents());
    };

    window.addEventListener("air-scent-ward-scents-changed", onLocal);

    const ingest = async (state) => {
      if (cancelled || pushingRef.current) return;
      const rev = Number(state?.rev) || 0;
      if (lastRevRef.current && rev && rev < lastRevRef.current) return;
      const remote = normalizeWardScents(state?.wardScents);
      const remoteFp = wardScentsFingerprint(remote);
      const localFp = wardScentsFingerprint(loadWardScents());

      if (!hydratedRef.current) {
        hydratedRef.current = true;
        if (rev > lastRevRef.current) lastRevRef.current = rev;
        // 이 화면에서 연결 전에 향을 바꿨으면 서버로 올린다.
        if (dirtyRef.current) {
          dirtyRef.current = false;
          await push(loadWardScents());
          return;
        }
        // 서버에 향이 없으면 이 브라우저 값을 한 번 올리고, 있으면 서버 이름표를 따른다.
        if (remoteFp === EMPTY && localFp !== EMPTY) {
          await push(loadWardScents());
          return;
        }
        lastFpRef.current = remoteFp;
        if (remoteFp !== localFp) applyRemote(remote);
        return;
      }

      if (remoteFp === localFp) {
        lastFpRef.current = localFp;
        if (rev > lastRevRef.current) lastRevRef.current = rev;
        return;
      }
      // 이 화면에서 방금 고친 향만 서버로 올린다. 다른 PC의 옛 값으로 덮지 않는다.
      if (lastFpRef.current !== null && localFp !== lastFpRef.current) {
        await push(loadWardScents());
        return;
      }
      if (rev > lastRevRef.current) lastRevRef.current = rev;
      lastFpRef.current = remoteFp;
      applyRemote(remote);
    };

    const poll = async () => {
      try {
        const state = await fetchMoveUi();
        await ingest(state);
      } catch {
        // 서버가 아직 없으면 다음 조회에서 다시 맞춘다
      }
    };

    void poll();
    const timer = window.setInterval(() => {
      void poll();
    }, POLL_MS);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.removeEventListener("air-scent-ward-scents-changed", onLocal);
    };
  }, []);
}
