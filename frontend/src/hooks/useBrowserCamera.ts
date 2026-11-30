import { useCallback, useEffect, useRef, useState } from "react";
import { wsUrl } from "../services/ws";

export type BrowserCameraError = "unsupported" | "permission" | "connection" | "unavailable";

const CAPTURE_INTERVAL_MS = 100;
const MAX_FRAME_WIDTH = 1280;
const JPEG_QUALITY = 0.85;
const MAX_BUFFERED_BYTES = 524_288;

export function useBrowserCamera() {
  const [active, setActive] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<BrowserCameraError | null>(null);

  const streamRef = useRef<MediaStream | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const encodingRef = useRef(false);
  const activeRef = useRef(false);
  const startingRef = useRef(false);

  const cleanup = useCallback(() => {
    activeRef.current = false;
    startingRef.current = false;
    if (timerRef.current !== null) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (socketRef.current) {
      const ws = socketRef.current;
      socketRef.current = null;
      ws.onopen = null;
      ws.onclose = null;
      ws.onerror = null;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        ws.close();
      }
    }
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) {
        track.stop();
      }
      streamRef.current = null;
    }
    if (videoRef.current) {
      videoRef.current.srcObject = null;
      videoRef.current = null;
    }
    canvasRef.current = null;
    encodingRef.current = false;
    setActive(false);
    setStarting(false);
  }, []);

  const stop = useCallback(() => {
    cleanup();
    setError(null);
  }, [cleanup]);

  const start = useCallback(async () => {
    if (activeRef.current || startingRef.current) return;
    setError(null);

    if (!navigator.mediaDevices?.getUserMedia) {
      setError("unsupported");
      return;
    }

    startingRef.current = true;
    setStarting(true);
    let mediaStream: MediaStream;
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: MAX_FRAME_WIDTH },
          height: { ideal: 720 },
        },
        audio: false,
      });
    } catch (err) {
      startingRef.current = false;
      setStarting(false);
      const name = err instanceof DOMException ? err.name : "";
      setError(name === "NotAllowedError" || name === "SecurityError" ? "permission" : "unavailable");
      return;
    }

    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.srcObject = mediaStream;
    try {
      await video.play();
    } catch {
      for (const track of mediaStream.getTracks()) {
        track.stop();
      }
      startingRef.current = false;
      setStarting(false);
      setError("unavailable");
      return;
    }

    const socket = new WebSocket(wsUrl("/ws/camera"));
    socket.binaryType = "arraybuffer";

    streamRef.current = mediaStream;
    videoRef.current = video;
    canvasRef.current = document.createElement("canvas");
    socketRef.current = socket;

    socket.onopen = () => {
      if (socketRef.current !== socket) return;
      startingRef.current = false;
      activeRef.current = true;
      setStarting(false);
      setActive(true);

      timerRef.current = setInterval(() => {
        const ws = socketRef.current;
        const vid = videoRef.current;
        const canvas = canvasRef.current;
        if (!ws || !vid || !canvas || ws.readyState !== WebSocket.OPEN) return;
        if (encodingRef.current || ws.bufferedAmount > MAX_BUFFERED_BYTES) return;
        if (vid.videoWidth <= 0 || vid.videoHeight <= 0) return;

        const targetWidth = Math.min(MAX_FRAME_WIDTH, vid.videoWidth);
        const targetHeight = Math.max(1, Math.round((vid.videoHeight * targetWidth) / vid.videoWidth));
        if (canvas.width !== targetWidth || canvas.height !== targetHeight) {
          canvas.width = targetWidth;
          canvas.height = targetHeight;
        }
        const ctx = canvas.getContext("2d");
        if (!ctx) return;

        ctx.drawImage(vid, 0, 0, targetWidth, targetHeight);
        encodingRef.current = true;
        canvas.toBlob(
          async (blob) => {
            try {
              if (!blob || !activeRef.current || socketRef.current?.readyState !== WebSocket.OPEN) {
                return;
              }
              socketRef.current.send(await blob.arrayBuffer());
            } finally {
              encodingRef.current = false;
            }
          },
          "image/jpeg",
          JPEG_QUALITY,
        );
      }, CAPTURE_INTERVAL_MS);
    };

    socket.onerror = () => {
      if (socketRef.current !== socket) return;
      cleanup();
      setError("connection");
    };

    socket.onclose = () => {
      if (socketRef.current !== socket) return;
      const hadError = activeRef.current || startingRef.current;
      cleanup();
      if (hadError) {
        setError("connection");
      }
    };
  }, [cleanup]);

  const toggle = useCallback(() => {
    if (activeRef.current || startingRef.current) {
      stop();
      return;
    }
    void start();
  }, [start, stop]);

  useEffect(() => cleanup, [cleanup]);

  return { active, starting, error, start, stop, toggle };
}
