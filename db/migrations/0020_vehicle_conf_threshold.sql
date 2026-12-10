-- 0020_vehicle_conf_threshold.sql
-- Menambahkan ambang batas keyakinan (confidence threshold) deteksi kendaraan/motor
-- per kamera yang dapat diatur oleh Admin (rentang 0.10 .. 0.95, default 0.25).

ALTER TABLE camera_alert_settings
  ADD COLUMN IF NOT EXISTS vehicle_conf_threshold real NOT NULL DEFAULT 0.25;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conname = 'camera_alert_settings_vehicle_conf_threshold_check'
  ) THEN
    ALTER TABLE camera_alert_settings
      ADD CONSTRAINT camera_alert_settings_vehicle_conf_threshold_check
      CHECK (vehicle_conf_threshold >= 0.10 AND vehicle_conf_threshold <= 0.95);
  END IF;
END $$;
