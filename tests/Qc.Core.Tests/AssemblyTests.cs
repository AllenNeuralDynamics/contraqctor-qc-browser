using System.Reflection;

namespace Qc.Core.Tests;

public class AssemblyTests
{
    [Fact]
    public void CoreAssemblyLoads()
    {
        var assembly = Assembly.Load(new AssemblyName("Qc.Core"));
        Assert.Equal("Qc.Core", assembly.GetName().Name);
    }
}
