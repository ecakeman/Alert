package system

import (
	"os"
	"testing"

	"github.com/ecakeman/alertflow/backend/internal/testdb"
)

func TestMain(m *testing.M) { os.Exit(testdb.Run(m)) }
