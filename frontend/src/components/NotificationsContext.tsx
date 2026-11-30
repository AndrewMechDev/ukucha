import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useUnitStream } from "../hooks/useUnitStream";

export type NotificationSeverity = "critical" | "caution" | "safe";

export type AppNotification = {
  id: number;
  tipo: string;
  severity: NotificationSeverity;
  unit: string;
  zone: string;
  description: string;
  timestamp: string;
  acknowledged: boolean;
  count: number;
};

type NotificationsContextValue = {
  notifications: AppNotification[];
  unacknowledgedCount: number;
  acknowledge: (id: number) => void;
};

const NotificationsContext = createContext<NotificationsContextValue | null>(null);

// Solo hay un robot real conectado hoy (esp32s3_campo) -- se etiqueta con
// la misma identidad que ya usa UnitDashboard para esa unidad, no se
// inventan alertas de una flota de 4 que no existe fisicamente.
const REAL_UNIT = { name: "Ukucha-01", zone: "Zona Norte" };

const PERSON_DETECTED_MAX_PER_WINDOW = 3;
const PERSON_DETECTED_WINDOW_MS = 60_000;
const MAX_NOTIFICATIONS = 50;

type EdgeState = {
  alerta: boolean;
  critica: boolean;
  entrapments: ReadonlySet<string>;
  pir: boolean;
  gasHigh: boolean;
  dustHigh: boolean;
  stale: boolean;
};

const initialEdgeState: EdgeState = {
  alerta: false,
  critica: false,
  entrapments: new Set<string>(),
  pir: false,
  gasHigh: false,
  dustHigh: false,
  stale: false,
};

/** Deriva notificaciones reales de deteccion de flanco (false->true) sobre
 * cada EnrichedFrameOutput de /ws/stream -- la misma logica que ya corre
 * en backend/services/event_detector.py, replicada del lado del cliente
 * para no tener que exponer una tabla/endpoint nuevo del backend. */
export function NotificationsProvider({ children }: { children: ReactNode }) {
  const { data: frame } = useUnitStream();
  const [notifications, setNotifications] = useState<AppNotification[]>([]);
  const idCounter = useRef(0);
  const edgeState = useRef<EdgeState>({ ...initialEdgeState });
  const personDetectedTimestamps = useRef<number[]>([]);

  useEffect(() => {
    if (!frame) return;
    const simulatedSensors = frame.env.source === "simulated";
    const sensorSuffix = simulatedSensors ? " (simulado)" : "";

    const push = (tipo: string, severity: NotificationSeverity, description: string) => {
      idCounter.current += 1;
      const entry: AppNotification = {
        id: idCounter.current,
        tipo,
        severity,
        unit: REAL_UNIT.name,
        zone: REAL_UNIT.zone,
        description,
        timestamp: frame.timestamp,
        acknowledged: false,
        count: 1,
      };
      setNotifications((list) => [entry, ...list].slice(0, MAX_NOTIFICATIONS));
    };

    // Rate limit: maximo 3 "persona detectada" por minuto -- las que
    // excedan la ventana se acumulan en la ultima notificacion en vez de
    // saturar el dashboard con una fila nueva por cada una.
    const pushPersonDetected = (description: string) => {
      const now = Date.now();
      const recent = personDetectedTimestamps.current.filter(
        (t) => now - t < PERSON_DETECTED_WINDOW_MS,
      );
      if (recent.length >= PERSON_DETECTED_MAX_PER_WINDOW) {
        setNotifications((list) => {
          if (list.length === 0 || list[0].tipo !== "caida_detectada") return list;
          const [head, ...rest] = list;
          return [{ ...head, count: head.count + 1, timestamp: frame.timestamp }, ...rest];
        });
        return;
      }
      recent.push(now);
      personDetectedTimestamps.current = recent;
      push("caida_detectada", "critical", description);
    };

    const prev = edgeState.current;

    if (frame.fall.hay_critica && !prev.critica) {
      push("caida_critica", "critical", "Persona en el suelo por tiempo prolongado");
    }
    if (frame.fall.hay_alerta && !prev.alerta) {
      pushPersonDetected("Posible caída detectada");
    }
    const entrapments = new Set(frame.fusion.possible_entrapment_ids ?? []);
    for (const trackKey of entrapments) {
      if (!prev.entrapments.has(trackKey)) {
        push("posible_atrapamiento", "caution", "Indicio visual compatible con atrapamiento");
      }
    }
    const pirNow = !frame.env.stale && frame.env.pir_detected === true;
    if (pirNow && !prev.pir) {
      push("movimiento_detectado", "caution", `Movimiento detectado por el sensor PIR${sensorSuffix}`);
    }
    const mq1 = frame.env.gas?.mq1 ?? null;
    const mq2 = frame.env.gas?.mq2 ?? null;
    const gasHighNow = simulatedSensors && !frame.env.stale && ((mq1 !== null && mq1 >= 1150) || (mq2 !== null && mq2 >= 720));
    if (gasHighNow && !prev.gasHigh) {
      push("gas_elevado", "critical", "Pico relativo de gas en MQ7/MQ136 (simulado)");
    } else if (!gasHighNow && prev.gasHigh && !frame.env.stale) {
      push("ambiente_optimo", "safe", "Niveles de gas de vuelta en rango óptimo (simulado)");
    }
    const dust = frame.env.dust_ugm3 ?? null;
    const dustHighNow = simulatedSensors && !frame.env.stale && dust !== null && dust >= 55;
    if (dustHighNow && !prev.dustHigh) {
      push("polvo_elevado", "caution", "Material particulado PM2.5 elevado (simulado)");
    } else if (!dustHighNow && prev.dustHigh && !frame.env.stale) {
      push("ambiente_optimo", "safe", "Calidad de aire y polvo en rango óptimo (simulado)");
    }
    const staleNow = frame.audio.stale || frame.env.stale;
    if (staleNow && !prev.stale) {
      push("senal_debil", "caution", `Datos de telemetria atrasados o enlace inestable${sensorSuffix}`);
    }

    edgeState.current = {
      alerta: frame.fall.hay_alerta,
      critica: frame.fall.hay_critica,
      entrapments,
      pir: pirNow,
      gasHigh: gasHighNow,
      dustHigh: dustHighNow,
      stale: staleNow,
    };
  }, [frame]);

  const acknowledge = (id: number) => {
    setNotifications((list) =>
      list.map((notification) => (notification.id === id ? { ...notification, acknowledged: true } : notification)),
    );
  };

  const unacknowledgedCount = notifications.filter((n) => !n.acknowledged).length;

  return (
    <NotificationsContext.Provider value={{ notifications, unacknowledgedCount, acknowledge }}>
      {children}
    </NotificationsContext.Provider>
  );
}

export function useNotifications(): NotificationsContextValue {
  const ctx = useContext(NotificationsContext);
  if (!ctx) throw new Error("useNotifications debe usarse dentro de NotificationsProvider");
  return ctx;
}
