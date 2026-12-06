"use client";

import { useRef, useState } from "react";
import { useRouter } from "next/navigation";

// Visit Studio first so storage is chosen before importing any audio.
export function useTrackSeparation(trackId: string, fallbackError: string) {
  const router = useRouter();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const locked = useRef(false);
  const start = () => {
    if (locked.current) return;
    locked.current = true; setPending(true); setError(null);
    try {
      window.dispatchEvent(new Event("musicscope:leaving-library"));
      router.push(`/studio?track=${encodeURIComponent(trackId)}`);
    } catch {
      locked.current = false; setPending(false); setError(fallbackError);
    }
  };
  return { start, pending, error };
}
