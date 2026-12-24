/**
 * @fileoverview Remotion entrypoint registering `LucidiaRoot` with the bundler.
 */

import { registerRoot } from "remotion";
import { LucidiaRoot } from "./Root";

// Register the single parameterized LucidiaScene composition root.
registerRoot(LucidiaRoot);
