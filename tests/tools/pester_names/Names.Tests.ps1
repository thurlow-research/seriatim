# Not a deploy test: CI runs it to check which Pester names declare a TD ID (ci.yml).
# Only ZZ1, ZZ2 and ZZ3 pass with an ID. Every other bracket here must credit nothing.
Describe 'names.[ZZ4] in the top block' {
    Context '[ZZ5] in a nested block' {
        It 'keeps its log' { $true | Should -BeTrue }
    }

    Context -Name '[ZZ6] in a named block' {
        It 'keeps its log too' { $true | Should -BeTrue }
    }

    It 'mentions a dot.[ZZ7] inside its title' { $true | Should -BeTrue }

    It '[string] [ZZ10] follows a group that is no ID' { $true | Should -BeTrue }

    It '<Value> comes from data' -ForEach @(@{ Value = '[ZZ8]' }) { $true | Should -BeTrue }

    It '[ZZ1] declares one ID' { $true | Should -BeTrue }

    # Fails on purpose: run_pester.ps1 must throw, and ZZ9 must not be credited.
    It '[ZZ9] fails' { $true | Should -BeFalse }

    Context 'nested' {
        It '[ZZ2] [ZZ3] declares two' { $true | Should -BeTrue }
    }
}
