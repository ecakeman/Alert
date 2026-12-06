// Package db opens the system database and applies the embedded MySQL migrations.
package db

import (
	"context"
	"database/sql"
	"embed"
	"fmt"
	"io/fs"
	"time"

	"github.com/go-sql-driver/mysql"
	"github.com/pressly/goose/v3"
)

//go:embed migrations/*.sql
var migrations embed.FS

const DefaultDSN = "alertflow:alertflow@tcp(127.0.0.1:3306)/alertflow_system?parseTime=true"

// Session locks serialize cold starts across replicas and are held by goose on one connection.
type migrationLock struct{}

func (migrationLock) SessionLock(ctx context.Context, c *sql.Conn) error {
	var ok sql.NullInt64
	if err := c.QueryRowContext(ctx, "SELECT GET_LOCK('alertflow.goose', 120)").Scan(&ok); err != nil {
		return err
	}
	if !ok.Valid || ok.Int64 != 1 {
		return fmt.Errorf("timed out acquiring alertflow.goose migration lock")
	}
	return nil
}
func (migrationLock) SessionUnlock(ctx context.Context, c *sql.Conn) error {
	var ok sql.NullInt64
	if err := c.QueryRowContext(ctx, "SELECT RELEASE_LOCK('alertflow.goose')").Scan(&ok); err != nil {
		return err
	}
	if !ok.Valid || ok.Int64 != 1 {
		return fmt.Errorf("alertflow.goose session lock lost")
	}
	return nil
}

func Open(dsn string) (*sql.DB, error) {
	cfg, err := mysql.ParseDSN(dsn)
	if err != nil {
		return nil, err
	}
	if cfg.DBName != "alertflow_system" {
		return nil, fmt.Errorf("select alertflow_system in the MySQL DSN")
	}
	cfg.ParseTime = true
	cfg.Loc = time.UTC
	if cfg.Params == nil {
		cfg.Params = make(map[string]string)
	}
	cfg.Params["time_zone"] = "'+00:00'"
	cfg.Params["transaction_isolation"] = "'READ-COMMITTED'"
	connector, err := mysql.NewConnector(cfg)
	if err != nil {
		return nil, err
	}
	conn := sql.OpenDB(connector)
	conn.SetMaxOpenConns(16)
	files, err := fs.Sub(migrations, "migrations")
	if err == nil {
		var p *goose.Provider
		p, err = goose.NewProvider(goose.DialectMySQL, conn, files, goose.WithSessionLocker(migrationLock{}))
		if err == nil {
			_, err = p.Up(context.Background())
		}
	}
	if err != nil {
		_ = conn.Close()
		return nil, fmt.Errorf("migrate mysql: %w", err)
	}
	return conn, nil
}
