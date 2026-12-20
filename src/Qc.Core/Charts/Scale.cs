namespace Qc.Core.Charts;

/// <summary>A linear map from data values to pixels, with round tick values.</summary>
public sealed class Scale
{
    private Scale(double min, double max, double pixels)
    {
        Min = min;
        Max = max;
        Pixels = pixels;
    }

    /// <summary>The value mapped to pixel 0.</summary>
    public double Min { get; }

    /// <summary>The value mapped to <see cref="Pixels"/>.</summary>
    public double Max { get; }

    /// <summary>Length of the axis in pixels.</summary>
    public double Pixels { get; }

    /// <summary>
    /// A scale mapping <paramref name="min"/> to 0 and <paramref name="max"/> to <paramref name="pixels"/>.
    /// Reversed bounds are swapped; equal bounds are widened (by 1, or by a tenth of the value) so the
    /// value maps to the middle. A bound that is not finite (NaN or infinite) is replaced by the other one,
    /// and with neither finite the scale is 0 to 1.
    /// </summary>
    public static Scale Linear(double min, double max, double pixels)
    {
        (min, max) = (double.IsFinite(min), double.IsFinite(max)) switch
        {
            (true, true) => (min, max),
            (true, false) => (min, min),
            (false, true) => (max, max),
            _ => (0, 1),
        };
        if (min > max) (min, max) = (max, min);
        if (min == max)
        {
            var pad = min == 0 ? 1 : Math.Abs(min) / 10;
            (min, max) = (min - pad, max + pad);
        }
        return new Scale(min, max, pixels);
    }

    /// <summary>The pixel of <paramref name="value"/>, from 0 at <see cref="Min"/> to <see cref="Pixels"/> at <see cref="Max"/>.</summary>
    public double Map(double value) => (value - Min) / (Max - Min) * Pixels;

    /// <summary>
    /// This scale with its bounds widened to the step of <see cref="Ticks"/>(<paramref name="count"/>), so the
    /// first and last ticks sit on the ends of the axis.
    /// </summary>
    public Scale Nice(int count)
    {
        var step = Step(count);
        return new Scale(Math.Floor(Min / step + 1e-9) * step, Math.Ceiling(Max / step - 1e-9) * step, Pixels);
    }

    /// <summary>
    /// About <paramref name="count"/> round values (steps of 1, 2 or 5 times a power of ten) inside the
    /// bounds, in ascending order.
    /// </summary>
    public IReadOnlyList<double> Ticks(int count)
    {
        var step = Step(count);

        // round each tick to the step's precision, so 3 * 0.02 is 0.06 and not 0.060000000000000005
        var digits = Math.Clamp(-(int)Math.Floor(Math.Log10(step)) + 1, 0, 15);
        var first = Math.Ceiling(Min / step - 1e-9);
        var last = Math.Floor(Max / step + 1e-9);
        var ticks = new List<double>();
        for (var i = first; i <= last; i++)
        {
            var tick = Math.Round(i * step, digits);
            ticks.Add(tick == 0 ? 0 : tick);
        }
        return ticks;
    }

    private double Step(int count)
    {
        var rough = (Max - Min) / Math.Max(1, count);
        var power = Math.Pow(10, Math.Floor(Math.Log10(rough)));
        var error = rough / power;
        return power * (error >= Math.Sqrt(50) ? 10 : error >= Math.Sqrt(10) ? 5 : error >= Math.Sqrt(2) ? 2 : 1);
    }
}
