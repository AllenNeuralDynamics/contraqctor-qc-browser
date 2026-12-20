using System.Reflection;

namespace Qc.Data.Tests;

public class AssemblyTests
{
    [Fact]
    public void DataAssemblyLoads()
    {
        var assembly = Assembly.Load(new AssemblyName("Qc.Data"));
        Assert.Equal("Qc.Data", assembly.GetName().Name);
    }
}
