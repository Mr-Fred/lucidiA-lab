/**
 * @fileoverview Remotion CLI rendering configuration for Lucidia Lab's kit package.
 */

import { Config } from "@remotion/cli/config";

// Prefer JPEG frames for faster headless Chromium serialization and lower disk usage.
Config.setVideoImageFormat("jpeg");
// Always allow deterministic re-renders over prior output paths.
Config.setOverwriteOutput(true);
