package playground

import kotlin.test.Test
import kotlin.test.assertEquals

class CalcTest {
    @Test
    fun add() {
        assertEquals(5, Calc.add(2, 3))
    }

    @Test
    fun multiply() {
        assertEquals(6, Calc.multiply(2, 3))
    }
}
