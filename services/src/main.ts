// One image, five services: SERVICE picks which one this process runs.
import { log, SERVICE } from "./common";

const services: Record<string, () => Promise<{ main: () => Promise<void> }>> = {
  gateway: () => import("./gateway"),
  payments: () => import("./payments"),
  ledger: () => import("./ledger"),
  bank: () => import("./bank"),
  notifier: () => import("./notifier"),
};

const load = services[SERVICE];
if (!load) {
  console.error(`Unknown SERVICE "${SERVICE}". Use one of: ${Object.keys(services).join(", ")}`);
  process.exit(1);
}

load()
  .then((m) => m.main())
  .catch((e) => {
    log("error", "service crashed on start", { error: String(e) });
    setTimeout(() => process.exit(1), 500);
  });
