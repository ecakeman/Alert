-- +goose Up
ALTER TABLE system.service_monitor_targets ADD COLUMN file_managed BOOLEAN NOT NULL DEFAULT FALSE;

-- +goose Down
ALTER TABLE system.service_monitor_targets DROP COLUMN file_managed;
